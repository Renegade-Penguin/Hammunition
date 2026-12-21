# SPDX-FileCopyrightText: Copyright (C) 2026 Renegade Penguin LLC
# SPDX-License-Identifier: GPL-3.0-or-later

"""Give gpsd a fresh open of each GPS receiver after a resume.  Issue #177.

Run as root by ``hammunition-gps-resume.service`` once the machine is back
from suspend or hibernation. Measured on the field laptop (#177): a USB
receiver is not re-enumerated across a suspend, so nothing removes and re-adds
it, and gpsd can keep a tty that has gone quiet. Every recovery that worked
gave gpsd a fresh open of the receiver.

What it does, one journal line per action:

1. Wait boundedly up to ``--settle-window`` seconds (3 s) if no ``/dev/gpsN``
   is present yet, catching USB receivers that take a moment to re-enumerate
   after ``suspend.target``. If still absent: nothing. A parked or unplugged
   receiver is never woken.
2. Validate ``--control-socket`` with ``os.lstat``: absent means gpsd is not
   running (nothing to do; ``gpsdctl add`` would start a gpsd of its own
   outside systemd). A symlink, non-socket, or (when running as root) a socket
   not owned by root or writable by group or others is refused.
3. For each receiver, ``gpsdctl remove`` then ``gpsdctl add``, by the path gpsd
   reports for it (``?DEVICES;``): the tty, as ``gpsdctl@`` registers it, or
   ``/dev/gpsN`` where gpsd was configured with that name.
4. ``?DEVICES;`` again, two seconds at most. No device, or no answer:
   ``systemctl try-restart gpsd.service``, wait boundedly for the validated
   control socket to reappear, re-discover receivers, and run ``gpsdctl add``
   for each before entering the data check.
5. **Data check.** gpsd's socket is watched (``?WATCH``) for ``--data-window``
   seconds (20). A ``SKY`` or ``TPV`` report for the receiver, or any report
   with ``mode`` of 1 or more, means it is alive. Satellites without a fix are
   alive (a cold fix takes a minute); silence is the fault.
6. **Escalation, only on silence, once per receiver.** The receiver's own USB
   device directory is found by walking up from ``/sys/class/tty/<tty>/device``
   to the first directory with ``idVendor`` and ``idProduct`` whose child is the
   tty's interface (``<device>:1.0``), so a hub is never taken for the receiver.
   Its ``authorized`` is written ``0``, then ``1`` after ``--cycle-pause``
   seconds: the switch ``hammunition hardware park`` and ``wake`` use, and a
   power cycle that loses the receiver's warm start. If ``power/control`` is
   present under the same USB device directory, ``on`` is written so Linux
   runtime PM does not autosuspend the receiver again. Every sysfs path passes
   a lexical and non-symlink guard (under ``<sysfs>/devices/``, no ``..``, a
   USB address, leaf ``authorized`` or ``power/control``). After the cycle, the
   script waits boundedly for either ``/dev/gpsN`` or the cycled USB device's
   sysfs tty directory to resolve to a device node in ``--dev`` (handling
   re-enumeration to a new tty number such as ``ttyACM1``). If gpsd does not
   list the resolved device within ``--relist-window`` seconds, ``gpsdctl add``
   registers it. The data check is then repeated once. With no ``authorized``
   or no device found, it falls back to ``systemctl try-restart gpsd.service``
   (once), re-registers receivers once the control socket is back, and repeats
   the data check.

Every line is also written to ``/run/hammunition/gps-resume.log`` (0644,
replaced at the start of each run, ``--log-file``): the journal of a system
unit needs ``systemd-journal`` membership, and ``hammunition hardware
gps-resume-report`` reads this file instead. A log that cannot be written
never stops the run.

The exit status is 0 only when data was seen from every receiver. Otherwise it
is 1 and the last line names the manual steps, so ``systemctl status`` shows
them.

gpsd's TCP port is read only after the control socket is seen, but a local
account could still answer on 127.0.0.1:2947 when gpsd's socket is not
holding it. The reply only chooses between the paths this script found in
``/dev`` and ``/sys`` and whether the receiver is alive; no path or command is
taken from it.

Standard library only. The file is installed whole under
``/usr/local/libexec/`` and run by ``/usr/bin/python3 -I``, which gpsd's own
package depends on; it imports nothing from Hammunition. The options exist
for the test suite; the unit passes none.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import socket
import stat
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

_GPS = re.compile(r"gps([0-9]+)")
_TTY_NAME = re.compile(r"tty[A-Za-z][A-Za-z0-9_-]{0,31}")
_USB_ADDRESS = re.compile(r"[0-9]+-[0-9]+(\.[0-9]+)*")
_WRITABLE_SYSFS_LEAVES = frozenset({"authorized", "power/control"})
_MAX_LINE_BYTES = 65536
_MAX_SOCKET_BYTES = 1024 * 1024
_MANUAL = (
    "recovery failed: park and wake the receiver from the tray, or run "
    "`hammunition hardware park gps-receiver` then `hammunition hardware wake gps-receiver`"
)


_LOG: list[int] = []
"""The open log file's descriptor, when there is one (a list, not a global)."""


def _sanitize_log(message: str) -> str:
    safe = message.encode("utf-8", "replace").decode("utf-8")
    return "".join(
        " " if ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "\u0085\u2028\u2029" else ch
        for ch in safe
    )


def open_log(path: str) -> None:
    """Replace the log with a new one, 0644. Never raises: no log is not a fault."""
    close_log()
    try:
        fd = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return
    with contextlib.suppress(OSError):
        os.fchmod(fd, 0o644)
    _LOG.append(fd)


def close_log() -> None:
    while _LOG:
        with contextlib.suppress(OSError):
            os.close(_LOG.pop())


def log(message: str, *, echo: bool = True) -> None:
    """One line to stdout (the journal) and to the log file; ``echo=False`` is the
    file alone, for the lines the journal already stamps itself."""
    clean = _sanitize_log(message)
    if echo:
        print(clean, flush=True)
    if _LOG:
        with contextlib.suppress(OSError):
            os.write(_LOG[0], (clean + "\n").encode("utf-8", "replace"))


def _is_device_node(path: Path, dev_root: Path) -> bool:
    """True when ``path`` is a non-symlink character device under ``dev_root``.

    In tests (where ``dev_root`` is not ``/dev``), unprivileged runs cannot
    create character devices with ``mknod``, so regular files are accepted as
    stand-ins; symlinks, directories, FIFOs and sockets are always refused.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    if stat.S_ISCHR(st.st_mode):
        return True
    return dev_root != Path("/dev") and stat.S_ISREG(st.st_mode)


def control_socket_status(path: str) -> tuple[bool, str]:
    """Validate that ``path`` is a real Unix domain socket (never a symlink).

    When running as root (``euid == 0``), also require root ownership and no
    group or other write bits.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, "absent"
    except OSError as exc:
        return False, f"unreadable ({exc})"
    if stat.S_ISLNK(st.st_mode):
        return False, "is a symlink"
    if not stat.S_ISSOCK(st.st_mode):
        return False, "is not a socket"
    if os.geteuid() == 0:
        if st.st_uid != 0:
            return False, f"is owned by uid {st.st_uid}, not root"
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return False, f"is writable by group or others (mode {stat.S_IMODE(st.st_mode):04o})"
    return True, "ok"


def receivers(dev: Path, *, quiet: bool = False) -> list[tuple[str, str]]:
    """``(/dev/gpsN, the device node it names)`` for each receiver, by number."""
    try:
        entries = list(dev.iterdir())
    except OSError:
        return []
    root = Path(os.path.realpath(dev))
    found: list[tuple[int, str, str]] = []
    for entry in entries:
        match = _GPS.fullmatch(entry.name)
        if match is None or not entry.is_symlink():
            continue
        node = Path(os.path.realpath(entry))
        if node.parent != root or not _is_device_node(node, root):
            if not quiet:
                log(f"{entry} does not name a device node in {dev}; skipped")
            continue
        found.append((int(match.group(1)), str(entry), str(dev / node.name)))
    return [(link, node) for _, link, node in sorted(found)]


def devices(host: str, port: int, timeout: float) -> list[str] | None:
    """The device paths gpsd reports, or None when it does not answer in time."""
    if timeout <= 0:
        return None
    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(b"?DEVICES;\n")
            buffer = b""
            total_bytes = 0
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                sock.settimeout(left)
                chunk = sock.recv(4096)
                if not chunk:
                    return None
                total_bytes += len(chunk)
                if total_bytes > _MAX_SOCKET_BYTES:
                    return None
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if len(line) > _MAX_LINE_BYTES:
                        continue
                    try:
                        message = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(message, dict) or message.get("class") != "DEVICES":
                        continue
                    listed = message.get("devices")
                    if not isinstance(listed, list):
                        return []
                    return [
                        d["path"]
                        for d in listed
                        if isinstance(d, dict) and isinstance(d.get("path"), str)
                    ]
                if len(buffer) > _MAX_LINE_BYTES:
                    return None
    except OSError:
        return None


def run(argv: list[str], env: dict[str, str]) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    said = (result.stderr or result.stdout).strip().splitlines()
    return result.returncode == 0, said[-1] if said else f"exit {result.returncode}"


def _outcome(ok: bool, detail: str) -> str:
    return "ok" if ok else f"failed: {detail}"


def watch(host: str, port: int, names: dict[int, set[str]], window: float) -> dict[int, float]:
    """Watch gpsd for ``window`` seconds; ``{receiver: seconds until its first report}``.

    ``names`` maps a receiver's index to the device paths gpsd might call it.
    """
    alive: dict[int, float] = {}
    if window <= 0 or not names:
        return alive
    start = time.monotonic()
    deadline = start + window
    try:
        with socket.create_connection((host, port), timeout=min(window, 2.0)) as sock:
            sock.sendall(b'?WATCH={"enable":true,"json":true};\n')
            buffer = b""
            total_bytes = 0
            while len(alive) < len(names):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                sock.settimeout(left)
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    break
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > _MAX_SOCKET_BYTES:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if len(line) > _MAX_LINE_BYTES:
                        continue
                    try:
                        message = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(message, dict):
                        continue
                    device = message.get("device")
                    mode = message.get("mode")
                    live = message.get("class") in ("SKY", "TPV") or (
                        isinstance(mode, int) and not isinstance(mode, bool) and mode >= 1
                    )
                    if not live or not isinstance(device, str):
                        continue
                    for index, known in names.items():
                        if device in known and index not in alive:
                            alive[index] = time.monotonic() - start
                if len(buffer) > _MAX_LINE_BYTES:
                    break
    except OSError:
        pass  # gpsd closed the watch or the socket failed: what was seen so far is the answer
    return alive


def guard_sysfs_leaf(path: str, sysfs: str, leaf: str) -> str:
    """Validate an allowed sysfs leaf under ``<sysfs>/devices/.../<usb_addr>/``.

    Lexical and symlink-safe: ``..`` and unnormalized paths are refused, ``leaf``
    must be ``authorized`` or ``power/control`` directly under a directory named
    like a USB address, and no component under ``<sysfs>/devices/`` may be a
    symlink.
    """
    if leaf not in _WRITABLE_SYSFS_LEAVES:
        raise ValueError(f"{leaf!r} is not an allowed sysfs leaf")
    if ".." in path.split("/") or os.path.normpath(path) != path:
        raise ValueError(f"{path!r} is not a normalized path")
    sysfs_norm = os.path.normpath(sysfs).rstrip("/")
    root = sysfs_norm + "/devices/"
    if not path.startswith(root):
        raise ValueError(f"{path!r} is not under {root}")
    parts = path[len(root) :].split("/")
    leaf_parts = leaf.split("/")
    if len(parts) < len(leaf_parts) + 1 or "" in parts:
        raise ValueError(f"{path!r} is not a device's {leaf} file")
    if parts[-len(leaf_parts) :] != leaf_parts:
        raise ValueError(f"{path!r} is not a device's {leaf} file")
    usb_addr = parts[-(len(leaf_parts) + 1)]
    if _USB_ADDRESS.fullmatch(usb_addr) is None:
        raise ValueError(f"{usb_addr!r} is not a USB device address")
    cursor = Path(sysfs_norm) / "devices"
    for comp in parts:
        cursor = cursor / comp
        if cursor.is_symlink():
            raise ValueError(f"{path!r} traverses a symlink at {cursor}")
    return path


def guard_authorized(path: str, sysfs: str) -> str:
    """The ``authorized`` file of a USB device under ``<sysfs>/devices/``, or ValueError."""
    return guard_sysfs_leaf(path, sysfs, "authorized")


def _usb_device(tty: str, sysfs: str) -> tuple[str, str]:
    """The receiver's ``(authorized path, interface dir name)`` from its tty, or ValueError."""
    if _TTY_NAME.fullmatch(tty) is None:
        raise ValueError(f"{tty!r} is not a valid tty name")
    root = os.path.realpath(sysfs)
    start = os.path.realpath(os.path.join(sysfs, "class", "tty", tty, "device"))
    if not os.path.isdir(start):
        raise ValueError(f"/sys/class/tty/{tty}/device is absent")
    child = start
    node = start
    while node.startswith(root + "/devices/"):
        if os.path.isfile(os.path.join(node, "idVendor")) and os.path.isfile(
            os.path.join(node, "idProduct")
        ):
            iface_name = os.path.basename(child)
            if not iface_name.startswith(os.path.basename(node) + ":"):
                raise ValueError(f"{node} is not the USB device the tty's interface belongs to")
            target = os.path.join(node, "authorized")
            if os.path.islink(target) or not os.path.isfile(target):
                raise ValueError(f"{node} has no authorized file")
            return guard_authorized(target, root), iface_name
        child, node = node, os.path.dirname(node)
    raise ValueError("no USB device directory above the tty")


def usb_authorized(tty: str, sysfs: str) -> str:
    """The receiver's own ``authorized`` file, found from its tty, or ValueError."""
    return _usb_device(tty, sysfs)[0]


def _sysfs_ttys_under(usb_dir: str, preferred_iface: str | None = None) -> list[str]:
    """TTY basenames under ``usb_dir``'s own USB interfaces.

    Checks ``<usb_dir>/<iface>/tty/<tty>`` (e.g. ``cdc_acm``) and
    ``<usb_dir>/<iface>/*/tty/<tty>`` (e.g. ``usb-serial``) without following
    symlinks, preferring ``preferred_iface`` when present.
    """
    usb_path = Path(usb_dir)
    usb_addr = usb_path.name
    if _USB_ADDRESS.fullmatch(usb_addr) is None:
        return []
    prefix = usb_addr + ":"
    found: list[str] = []

    def _collect_tty_dir(tty_dir: Path) -> None:
        if tty_dir.is_symlink() or not tty_dir.is_dir():
            return
        try:
            entries = sorted(tty_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if (
                not entry.is_symlink()
                and entry.is_dir()
                and _TTY_NAME.fullmatch(entry.name) is not None
                and entry.name not in found
            ):
                found.append(entry.name)

    try:
        children = sorted(usb_path.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    ifaces = [
        child
        for child in children
        if child.name.startswith(prefix) and not child.is_symlink() and child.is_dir()
    ]
    if preferred_iface is not None:
        ifaces.sort(key=lambda p: (p.name != preferred_iface, p.name))
    for iface in ifaces:
        _collect_tty_dir(iface / "tty")
        try:
            sub_entries = sorted(iface.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for sub in sub_entries:
            if sub.name == "tty" or sub.is_symlink() or not sub.is_dir():
                continue
            _collect_tty_dir(sub / "tty")
    return found


def resolve_cycled_tty(
    link: str,
    usb_dir: str,
    dev: Path,
    sysfs: str,
    preferred_iface: str | None = None,
) -> str | None:
    """Resolve the post-power-cycle device node in ``dev`` for ``link`` / ``usb_dir``.

    Accepts ``link`` (``/dev/gpsN``) only when its resolved device node in
    ``dev`` has an existing ``/sys/class/tty/<tty>/device`` pointing inside
    ``usb_dir``. Otherwise scans ``<usb_dir>/*/tty/tty*`` and
    ``<usb_dir>/*/*/tty/tty*`` so a re-enumerated tty (such as ``ttyACM1``
    after ``ttyACM0``) is found with direct USB device ownership proof.
    """
    dev_root = Path(os.path.realpath(dev))
    usb_real = os.path.realpath(usb_dir)
    link_path = Path(link)
    if link_path.is_symlink():
        resolved = Path(os.path.realpath(link_path))
        if (
            resolved.parent == dev_root
            and _is_device_node(resolved, dev_root)
            and _TTY_NAME.fullmatch(resolved.name) is not None
        ):
            tty_dev_link = os.path.join(sysfs, "class", "tty", resolved.name, "device")
            if os.path.isdir(tty_dev_link):
                tty_dev_real = os.path.realpath(tty_dev_link)
                if tty_dev_real == usb_real or tty_dev_real.startswith(usb_real + os.sep):
                    return str(dev / resolved.name)
    for name in _sysfs_ttys_under(usb_dir, preferred_iface=preferred_iface):
        candidate = dev_root / name
        if _is_device_node(candidate, dev_root):
            return str(dev / name)
    return None


def write_value(path: str, value: str) -> None:
    parent = os.path.dirname(path) or "."
    name = os.path.basename(path)
    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{path} is not a regular file")
        payload = value.encode("ascii")
        written = 0
        while written < len(payload):
            count = os.write(fd, payload[written:])
            if count <= 0:
                raise OSError(f"short write to {path}")
            written += count
    finally:
        os.close(fd)


def wait_for(predicate: Callable[[], bool], window: float, *, interval: float = 0.2) -> bool:
    if window <= 0:
        return predicate()
    deadline = time.monotonic() + window
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(interval, max(deadline - time.monotonic(), 0.0)))


def _nonneg_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(value) or value < 0.0 or value > 3600.0:
        raise argparse.ArgumentTypeError(f"value must be between 0 and 3600 seconds: {raw!r}")
    return value


def _pos_float(raw: str) -> float:
    value = _nonneg_float(raw)
    if value <= 0.0:
        raise argparse.ArgumentTypeError(f"value must be greater than 0: {raw!r}")
    return value


def _port(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid port: {raw!r}") from exc
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"port must be between 1 and 65535: {raw!r}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hammunition-gps-resume")
    parser.add_argument("--dev", default="/dev")
    parser.add_argument("--sysfs", default="/sys")
    parser.add_argument("--gpsdctl", default="/usr/sbin/gpsdctl")
    parser.add_argument("--systemctl", default="/usr/bin/systemctl")
    parser.add_argument("--control-socket", default="/run/gpsd.sock")
    parser.add_argument("--gpsd-host", default="127.0.0.1")
    parser.add_argument("--gpsd-port", type=_port, default=2947)
    parser.add_argument("--timeout", type=_pos_float, default=2.0)
    parser.add_argument("--settle-window", type=_nonneg_float, default=3.0)
    parser.add_argument("--data-window", type=_nonneg_float, default=20.0)
    parser.add_argument("--cycle-pause", type=_nonneg_float, default=3.0)
    parser.add_argument("--reenum-window", type=_nonneg_float, default=10.0)
    parser.add_argument("--relist-window", type=_nonneg_float, default=5.0)
    parser.add_argument("--log-file", default="/run/hammunition/gps-resume.log")
    args = parser.parse_args(argv)
    open_log(args.log_file)
    try:
        log(
            f"gps-resume run started {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}",
            echo=False,
        )
        code = _run(args)
        log(f"gps-resume run finished: exit {code}", echo=False)
        return code
    finally:
        close_log()


def _run(args: argparse.Namespace) -> int:
    dev = Path(args.dev)
    found = receivers(dev)
    if not found and args.settle_window > 0:
        settled: list[tuple[str, str]] = []

        def _any_receiver() -> bool:
            current = receivers(dev, quiet=True)
            if current:
                settled.extend(current)
                return True
            return False

        if wait_for(_any_receiver, args.settle_window, interval=0.25):
            found = settled
            log(f"found {len(found)} receiver(s) during settle window")
    if not found:
        log("no /dev/gpsN: no receiver attached, or it is parked; nothing to do")
        return 0
    sock_ok, sock_reason = control_socket_status(args.control_socket)
    if not sock_ok:
        if sock_reason == "absent":
            log(f"{args.control_socket} is absent: gpsd is not running; nothing to do")
            return 0
        log(f"{args.control_socket} refused ({sock_reason}); refusing to run gpsdctl")
        return 1

    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "GPSD_SOCKET": args.control_socket}
    known = devices(args.gpsd_host, args.gpsd_port, args.timeout)
    any_add_failed = False
    for link, node in found:
        path = link if known is not None and link in known else node
        if known is None or path in known:
            ok, detail = run([args.gpsdctl, "remove", path], env)
            log(f"gpsdctl remove {path} ({link}): {_outcome(ok, detail)}")
        ok, detail = run([args.gpsdctl, "add", path], env)
        if not ok:
            any_add_failed = True
        log(f"gpsdctl add {path} ({link}): {_outcome(ok, detail)}")

    def restart_and_reregister(prefix: str | None) -> tuple[bool, list[tuple[str, str]]]:
        ok, detail = run([args.systemctl, "try-restart", "gpsd.service"], env)
        if prefix is not None:
            log(f"{prefix}; systemctl try-restart gpsd.service: {_outcome(ok, detail)}")
        else:
            log(f"systemctl try-restart gpsd.service: {_outcome(ok, detail)}")
        if not ok:
            return False, []
        socket_refusal: list[str] = []

        def _socket_ready() -> bool:
            ready, reason = control_socket_status(args.control_socket)
            if ready:
                return True
            if reason != "absent":
                socket_refusal.clear()
                socket_refusal.append(reason)
                return True
            return False

        if not wait_for(_socket_ready, args.relist_window):
            log(
                f"{args.control_socket} did not reappear within {args.relist_window:g} s "
                "after restart; skipping gpsdctl add"
            )
            return False, []
        if socket_refusal:
            log(
                f"{args.control_socket} refused after restart ({socket_refusal[0]}); "
                "skipping gpsdctl add"
            )
            return False, []
        current = receivers(dev)
        if not current:
            log("no /dev/gpsN after restart; skipping gpsdctl add")
            return False, []
        all_added = True
        for lnk, nd in current:
            target_path = lnk if known is not None and lnk in known else nd
            add_ok, add_detail = run([args.gpsdctl, "add", target_path], env)
            log(f"gpsdctl add {target_path} ({lnk}) after restart: {_outcome(add_ok, add_detail)}")
            if not add_ok:
                all_added = False
        if not all_added:
            return False, []
        return True, current

    restarted = False
    if any_add_failed:
        restarted = True
        restart_ok, refreshed = restart_and_reregister("gpsdctl add failed")
        if not restart_ok:
            log(_MANUAL)
            return 1
        found = refreshed
    else:
        after = devices(args.gpsd_host, args.gpsd_port, args.timeout)
        if after:
            log(f"gpsd reports {len(after)} device(s): {', '.join(after)}")
        else:
            why = "no answer" if after is None else "no device"
            restarted = True
            restart_ok, refreshed = restart_and_reregister(f"gpsd gave {why} to ?DEVICES")
            if not restart_ok:
                log(_MANUAL)
                return 1
            found = refreshed

    def names(link: str, node: str) -> set[str]:
        return {link, node, os.path.realpath(node), os.path.realpath(link)}

    def check(label: str, subset: dict[int, tuple[str, str]]) -> set[int]:
        seen = watch(
            args.gpsd_host,
            args.gpsd_port,
            {i: names(*pair) for i, pair in subset.items()},
            args.data_window,
        )
        for i, pair in subset.items():
            if i in seen:
                log(f"{label}: data from {pair[1]} within {seen[i]:.0f} s")
            else:
                log(f"{label}: {pair[1]} silent after {args.data_window:g} s")
        return set(seen)

    everyone = dict(enumerate(found))
    seen_first = check("data check", everyone)
    silent = {i: p for i, p in everyone.items() if i not in seen_first}
    sysfs_root = os.path.realpath(args.sysfs)
    for i, (link, node) in list(silent.items()):
        if i not in silent:
            continue
        tty = os.path.basename(node)
        try:
            target, iface_name = _usb_device(tty, args.sysfs)
        except ValueError as exc:
            log(f"{tty}: no USB power cycle possible ({exc})")
            if not restarted:
                restarted = True
                restart_ok, refreshed = restart_and_reregister(None)
                if restart_ok:
                    refreshed_map = dict(refreshed)
                    for idx, (s_link, s_node) in list(silent.items()):
                        updated = refreshed_map.get(s_link, s_node)
                        everyone[idx] = (s_link, updated)
                        silent[idx] = (s_link, updated)
                    for idx in check("data check after restart", dict(silent)):
                        silent.pop(idx, None)
            continue
        usb_dir = os.path.dirname(target)
        try:
            write_value(target, "0")
            log(f"{tty}: silent; wrote 0 to {target} (USB power cycle, once)")
            time.sleep(args.cycle_pause)
            write_value(target, "1")
            log(f"{tty}: wrote 1 to {target}")
        except OSError as exc:
            log(f"{tty}: writing {target} failed: {exc}")
            continue

        power_ctrl = os.path.join(usb_dir, "power", "control")
        try:
            guarded_power = guard_sysfs_leaf(power_ctrl, sysfs_root, "power/control")
        except ValueError as exc:
            log(f"{tty}: skipping power/control ({exc})")
        else:
            if os.path.lexists(guarded_power):
                try:
                    write_value(guarded_power, "on")
                    log(f"{tty}: wrote on to {guarded_power}")
                except OSError as exc:
                    log(f"{tty}: writing {guarded_power} failed: {exc}")

        resolved_node: list[str] = []

        def back(
            lnk: str = link,
            udir: str = usb_dir,
            iface: str = iface_name,
            out: list[str] = resolved_node,
        ) -> bool:
            candidate = resolve_cycled_tty(lnk, udir, dev, args.sysfs, preferred_iface=iface)
            if candidate is None:
                return False
            out.clear()
            out.append(candidate)
            return True

        if not wait_for(back, args.reenum_window):
            log(f"{tty}: did not reappear within {args.reenum_window:g} s")
            continue
        new_node = resolved_node[0]
        new_tty = os.path.basename(new_node)
        if new_node != node:
            log(f"{tty}: re-enumerated as {new_tty}")
        else:
            log(f"{tty}: re-enumerated")
        everyone[i] = (link, new_node)
        silent[i] = (link, new_node)

        def listed(lnk: str = link, n: str = new_node) -> bool:
            current_devs = devices(args.gpsd_host, args.gpsd_port, args.timeout) or []
            return n in current_devs or lnk in current_devs

        if not wait_for(listed, args.relist_window):
            sock_ok, sock_reason = control_socket_status(args.control_socket)
            if not sock_ok:
                log(
                    f"{args.control_socket} refused ({sock_reason}); "
                    f"skipping gpsdctl add {new_node}"
                )
                continue
            ok, detail = run([args.gpsdctl, "add", new_node], env)
            log(
                f"gpsd did not list {new_node} within {args.relist_window:g} s; "
                f"gpsdctl add: {_outcome(ok, detail)}"
            )
            if not ok:
                continue
        else:
            log(f"gpsd lists {new_node}")
        if i in check("data check after the cycle", {i: (link, new_node)}):
            silent.pop(i)
    # Receivers that came back are those the second check saw.
    remaining = [node for i, (_, node) in everyone.items() if i in silent]
    if not remaining:
        return 0
    log(f"no data from {', '.join(remaining)}")
    log(_MANUAL)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
