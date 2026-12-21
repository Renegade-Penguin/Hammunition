# SPDX-FileCopyrightText: Copyright (C) 2026 Renegade Penguin LLC
# SPDX-License-Identifier: GPL-3.0-or-later

"""The script the resume unit runs as root after a suspend (issue #177).

Everything it touches is a fake: ``gpsdctl`` and ``systemctl`` are shell
scripts that record their argv, gpsd is a loopback server answering
``?DEVICES;``, and ``/dev`` is a temporary directory holding a ``gps0``
symlink to a ``ttyACM0`` file, exactly the shape gpsd's own udev rule makes.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from hammunition.hardware import gps_resume_script as script


@dataclass
class Stream:
    """A watch answer: these reports, then the connection is held open silently."""

    reports: list[dict[str, object]]


def alive(device: str) -> Stream:
    return Stream([{"class": "SKY", "device": device, "satellites": []}])


class FakeGpsd:
    """A loopback gpsd: a VERSION banner, then one DEVICES reply per ``?DEVICES;``.

    ``answers`` is consumed one per connection: a list of paths is a reply,
    ``None`` is a gpsd that accepts and never answers.
    """

    def __init__(
        self,
        answers: list[list[str] | Stream | None],
        watches: list[Stream | None] | None = None,
    ) -> None:
        self.answers = list(answers)
        self.watches = None if watches is None else list(watches)
        self.asked = 0
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(4)
        self.port = self.server.getsockname()[1]
        self._stop = False
        self._held: list[socket.socket] = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:  # accept() raising is how close() ends the loop
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            if self._stop:
                conn.close()
                return
            conn.sendall(b'{"class":"VERSION","release":"3.25","proto_major":3}\r\n')
            data = b""
            while b";" not in data:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                data += chunk
            queue = self.watches if self.watches is not None and b"WATCH" in data else self.answers
            answer = queue.pop(0) if queue else []
            self.asked += 1
            if answer is None:
                self._held.append(conn)
                continue
            if isinstance(answer, Stream):
                for report in answer.reports:
                    conn.sendall(json.dumps(report).encode() + b"\r\n")
                self._held.append(conn)
                continue
            devices = [{"class": "DEVICE", "path": p, "driver": "u-blox"} for p in answer]
            reply = json.dumps({"class": "DEVICES", "devices": devices})
            conn.sendall(reply.encode() + b"\r\n")
            conn.close()

    def close(self) -> None:
        """Stop serving and wait for the thread: ``shutdown`` wakes ``accept()``
        (a bare ``close`` does not on Linux, and the thread would then accept
        on whichever socket next reuses the descriptor number)."""
        self._stop = True
        with contextlib.suppress(OSError):
            self.server.shutdown(socket.SHUT_RDWR)
        self.server.close()
        self.thread.join(timeout=5.0)
        for conn in self._held:
            conn.close()


@pytest.fixture
def machine(tmp_path: Path) -> dict[str, Path]:
    dev = tmp_path / "dev"
    dev.mkdir()
    log = tmp_path / "ran.log"
    tools = {}
    for name, code in (("gpsdctl", 0), ("systemctl", 0)):
        tool = tmp_path / name
        tool.write_text(
            f'#!/bin/sh\necho "{name} $* GPSD_SOCKET=$GPSD_SOCKET" >> {log}\nexit {code}\n'
        )
        tool.chmod(0o755)
        tools[name] = tool
    control = tmp_path / "gpsd.sock"
    os.mknod(control, stat.S_IFSOCK | 0o600)
    runlog = tmp_path / "run" / "gps-resume.log"
    runlog.parent.mkdir()
    return {
        "dev": dev,
        "log": log,
        "runlog": runlog,
        "control": control,
        "sysfs": tmp_path / "sys",
        **tools,
    }


def _receiver(dev: Path, number: int = 0, tty: str = "ttyACM0") -> None:
    (dev / tty).write_text("")
    (dev / f"gps{number}").symlink_to(tty)


@pytest.fixture
def gpsd() -> Iterator[list[FakeGpsd]]:
    made: list[FakeGpsd] = []
    yield made
    for server in made:
        server.close()


def _argv(
    m: dict[str, Path],
    server: FakeGpsd | None,
    timeout: float = 2.0,
    data_window: float = 1.0,
    settle_window: float = 0.0,
) -> list[str]:
    """The script's argv against the fake machine.

    ``data_window`` is how long a data check waits before calling a receiver
    silent. A check returns the moment every receiver has reported, so a test
    whose receiver answers at once pays nothing for a long window; the default
    is for the tests that need a window to *expire*, and it is a second rather
    than the 0.4 s it was because a loaded CI runner once took longer than that
    to schedule the fake gpsd's thread (Python 3.14, 2026-10-04).
    """
    port = server.port if server is not None else 9
    return [
        "--settle-window",
        f"{settle_window:g}",
        "--data-window",
        f"{data_window:g}",
        "--cycle-pause",
        "0.01",
        "--reenum-window",
        "0.5",
        "--relist-window",
        "0.3",
        "--sysfs",
        str(m["sysfs"]),
        "--dev",
        str(m["dev"]),
        "--gpsdctl",
        str(m["gpsdctl"]),
        "--systemctl",
        str(m["systemctl"]),
        "--control-socket",
        str(m["control"]),
        "--gpsd-port",
        str(port),
        "--timeout",
        str(timeout),
        "--log-file",
        str(m["runlog"]),
    ]


def _ran(m: dict[str, Path]) -> list[str]:
    if not m["log"].exists():
        return []
    return m["log"].read_text().splitlines()


def test_a_closed_fake_gpsd_has_no_thread_left_in_accept() -> None:
    """The fixture's hygiene, held by a test because it once was not: a thread
    still blocked in ``accept()`` on a closed descriptor accepts for whichever
    later socket Linux hands that descriptor number, and answers it from a
    queue that is empty or another test's (three different tests failed on CI
    on 2026-10-04 with replies no fake in them could give)."""
    server = FakeGpsd([["/dev/ttyACM0"]])
    server.close()
    server.thread.join(timeout=2.0)
    assert not server.thread.is_alive()


def test_no_gps_symlink_does_nothing_so_a_parked_receiver_stays_parked(
    machine: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    (machine["dev"] / "ttyACM0").write_text("")  # a tty, but no /dev/gpsN
    assert script.main(_argv(machine, None)) == 0
    assert _ran(machine) == []
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1 and "nothing to do" in out[0]


def test_a_receiver_gpsd_knows_by_its_tty_is_removed_and_added_by_that_path(
    machine: dict[str, Path], gpsd: list[FakeGpsd], capsys: pytest.CaptureFixture[str]
) -> None:
    """gpsdctl@ttyACM0 registers /dev/ttyACM0, so that is the path to hand back."""
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    socket_env = f"GPSD_SOCKET={machine['control']}"
    assert _ran(machine) == [
        f"gpsdctl remove {tty} {socket_env}",
        f"gpsdctl add {tty} {socket_env}",
    ]
    out = capsys.readouterr().out.splitlines()
    assert any(line.startswith(f"gpsdctl remove {tty}") for line in out)
    assert any(line.startswith(f"gpsdctl add {tty}") for line in out)
    assert server.asked == 3


def test_a_receiver_gpsd_knows_by_its_gps_name_keeps_that_name(
    machine: dict[str, Path], gpsd: list[FakeGpsd]
) -> None:
    """DEVICES="/dev/gps0" in /etc/default/gpsd: re-adding the tty would give
    gpsd a second handle on the same port."""
    _receiver(machine["dev"])
    link = str(machine["dev"] / "gps0")
    server = FakeGpsd([[link], [link], alive(link)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    assert [line.split()[:3] for line in _ran(machine)] == [
        ["gpsdctl", "remove", link],
        ["gpsdctl", "add", link],
    ]


def test_every_receiver_in_number_order(machine: dict[str, Path], gpsd: list[FakeGpsd]) -> None:
    _receiver(machine["dev"], 10, "ttyACM2")
    _receiver(machine["dev"], 2, "ttyUSB0")
    ttys = [str(machine["dev"] / "ttyUSB0"), str(machine["dev"] / "ttyACM2")]
    server = FakeGpsd(
        [ttys, ttys, Stream([{"class": "TPV", "device": t, "mode": 1} for t in ttys])]
    )
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    assert [line.split()[1:3] for line in _ran(machine)] == [
        ["remove", ttys[0]],
        ["add", ttys[0]],
        ["remove", ttys[1]],
        ["add", ttys[1]],
    ]


def test_no_device_after_the_re_add_restarts_gpsd(
    machine: dict[str, Path], gpsd: list[FakeGpsd], capsys: pytest.CaptureFixture[str]
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    ran = _ran(machine)
    assert ran[-2].startswith("systemctl try-restart gpsd.service")
    assert ran[-1].startswith(f"gpsdctl add {tty}")
    assert "no device" in capsys.readouterr().out


def test_a_gpsd_that_does_not_answer_in_time_is_restarted(
    machine: dict[str, Path], gpsd: list[FakeGpsd], capsys: pytest.CaptureFixture[str]
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([None, None, alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, timeout=0.3, data_window=5.0)) == 0
    ran = _ran(machine)
    # Not knowing what gpsd holds, the tty gpsdctl@ registers is cycled.
    assert [line.split()[:3] for line in ran[:2]] == [
        ["gpsdctl", "remove", tty],
        ["gpsdctl", "add", tty],
    ]
    assert ran[-2].startswith("systemctl try-restart gpsd.service")
    assert ran[-1].startswith(f"gpsdctl add {tty}")
    assert "no answer" in capsys.readouterr().out


def test_nothing_listening_counts_as_no_answer(machine: dict[str, Path]) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    argv = _argv(machine, None)
    argv[argv.index("--gpsd-port") + 1] = str(port)
    assert script.main(argv) == 1  # nothing to watch either: silence
    ran = _ran(machine)
    assert ran[-2].startswith("systemctl try-restart gpsd.service")
    assert ran[-1].startswith(f"gpsdctl add {tty}")


def test_a_failed_restart_fails_the_unit(machine: dict[str, Path], gpsd: list[FakeGpsd]) -> None:
    _receiver(machine["dev"])
    machine["systemctl"].write_text(f'#!/bin/sh\necho "systemctl $*" >> {machine["log"]}\nexit 1\n')
    server = FakeGpsd([[], []])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 1


def test_a_failing_gpsdctl_add_restarts_and_fails_closed_when_still_failing(
    machine: dict[str, Path], gpsd: list[FakeGpsd], capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding R2-1 (X1): with a stale control socket where gpsdctl add fails
    both initially and after restart, a local TCP 2947 listener answering
    DEVICES + SKY must NOT make the helper exit 0."""
    _receiver(machine["dev"])
    machine["gpsdctl"].write_text(
        f'#!/bin/sh\necho "gpsdctl $*" >> {machine["log"]}\necho "no gpsd" >&2\nexit 1\n'
    )
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 1
    ran = _ran(machine)
    assert any(line.startswith("systemctl try-restart gpsd.service") for line in ran)
    assert server.asked == 1  # only initial ?DEVICES;; never entered watch()
    out = capsys.readouterr().out
    assert "failed: no gpsd" in out
    assert "hammunition hardware park gps-receiver" in out


def test_a_failing_initial_gpsdctl_add_recovers_when_restart_fixes_it(
    machine: dict[str, Path], gpsd: list[FakeGpsd]
) -> None:
    """If initial gpsdctl add fails but systemctl try-restart fixes gpsd so
    post-restart gpsdctl add succeeds, watch() runs and exits 0."""
    _receiver(machine["dev"])
    flag = machine["log"].parent / "restarted.flag"
    machine["systemctl"].write_text(
        f'#!/bin/sh\necho "systemctl $*" >> {machine["log"]}\n: > "{flag}"\nexit 0\n'
    )
    machine["systemctl"].chmod(0o755)
    machine["gpsdctl"].write_text(
        "#!/bin/sh\n"
        f'echo "gpsdctl $*" >> {machine["log"]}\n'
        f'if [ "$1" = "add" ] && [ ! -f "{flag}" ]; then echo "stale sock" >&2; exit 1; fi\n'
        "exit 0\n"
    )
    machine["gpsdctl"].chmod(0o755)
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    ran = _ran(machine)
    assert ran[-2].startswith("systemctl try-restart gpsd.service")
    assert ran[-1].startswith(f"gpsdctl add {tty}")


def test_post_cycle_failing_gpsdctl_add_does_not_trust_watch(
    machine: dict[str, Path], usb: dict[str, object], gpsd: list[FakeGpsd]
) -> None:
    """In USB power-cycle escalation, if gpsdctl add fails after relist timeout,
    a TCP 2947 SKY reply must NOT mark the receiver recovered."""
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    count_file = machine["log"].parent / "add-count"
    machine["gpsdctl"].write_text(
        "#!/bin/sh\n"
        f'echo "gpsdctl $*" >> {machine["log"]}\n'
        'if [ "$1" = "add" ]; then\n'
        f'  if [ -f "{count_file}" ]; then echo "socket broken" >&2; exit 1; fi\n'
        f'  : > "{count_file}"\n'
        "fi\n"
        "exit 0\n"
    )
    machine["gpsdctl"].chmod(0o755)
    server = FakeGpsd([[tty], [tty]], watches=[None, alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 1


def test_no_control_socket_means_no_gpsd_and_nothing_is_run(
    machine: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """gpsdctl add starts a gpsd of its own when none is listening; the unit
    must never leave one running outside systemd."""
    _receiver(machine["dev"])
    machine["control"].unlink()
    assert script.main(_argv(machine, None)) == 0
    assert _ran(machine) == []
    assert "gpsd is not running" in capsys.readouterr().out


def test_a_gps_symlink_pointing_outside_dev_is_skipped(
    machine: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "elsewhere"
    outside.write_text("")
    (machine["dev"] / "gps0").symlink_to(outside)
    assert script.main(_argv(machine, None)) == 0
    assert _ran(machine) == []
    out = capsys.readouterr().out
    assert "skipped" in out and "nothing to do" in out


def test_a_name_that_only_starts_with_gps_is_not_a_receiver(
    machine: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    (machine["dev"] / "ttyACM0").write_text("")
    (machine["dev"] / "gpsx").symlink_to("ttyACM0")
    (machine["dev"] / "gps0-old").symlink_to("ttyACM0")
    assert script.main(_argv(machine, None)) == 0
    assert _ran(machine) == []


def test_the_installed_file_runs_on_its_own(
    machine: dict[str, Path], gpsd: list[FakeGpsd], tmp_path: Path
) -> None:
    """What the unit runs is the composed file, under ``python3 -I``, with no
    Hammunition on its path: it must import nothing of ours."""
    from hammunition.hardware.gps_resume import script_content

    installed = tmp_path / "hammunition-gps-resume"
    installed.write_text(script_content())
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], alive(tty)])
    gpsd.append(server)
    result = subprocess.run(
        [sys.executable, "-I", str(installed), *_argv(machine, server, data_window=5.0)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert [line.split()[:2] for line in _ran(machine)] == [
        ["gpsdctl", "remove"],
        ["gpsdctl", "add"],
    ]
    assert len(result.stdout.splitlines()) == 4


def test_the_script_imports_only_the_standard_library() -> None:
    import ast

    tree = ast.parse(Path(script.__file__).read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported, "the walk found no imports at all"
    assert all(name in sys.stdlib_module_names or name == "__future__" for name in imported), (
        imported
    )


# ---- the data check and the single escalation (issue #177) ----------------


@pytest.fixture
def usb(machine: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """A sysfs tree with the real layering and a recorder in place of the write.

    ``3-5`` is a hub (ids 0424:2422), ``3-5.1`` the receiver (ids set), and
    ``3-5.1:1.0`` its interface, which is what the tty's ``device`` names.
    Writing ``0`` removes the tty node, ``1`` brings it back.
    """
    sysfs = machine["sysfs"]
    hub = sysfs / "devices" / "pci0000:00" / "3-5"
    device = hub / "3-5.1"
    iface = device / "3-5.1:1.0"
    iface.mkdir(parents=True)
    for node, ids in ((hub, ("0424", "2422")), (device, ("1546", "01a9"))):
        (node / "idVendor").write_text(ids[0] + "\n")
        (node / "idProduct").write_text(ids[1] + "\n")
        (node / "authorized").write_text("1\n")
    tty = sysfs / "class" / "tty" / "ttyACM0"
    tty.mkdir(parents=True)
    (tty / "device").symlink_to(iface)
    writes: list[tuple[str, str]] = []
    node = machine["dev"] / "ttyACM0"

    def fake_write(path: str, value: str) -> None:
        writes.append((path, value))
        if value == "0":
            node.unlink(missing_ok=True)
        else:
            node.write_text("")

    monkeypatch.setattr(script, "write_value", fake_write)
    return {"writes": writes, "hub": hub, "device": device, "iface": iface}


def _writes(u: dict[str, object]) -> list[tuple[str, str]]:
    w = u["writes"]
    assert isinstance(w, list)
    return w


def test_data_after_the_re_add_means_no_cycle_and_exit_0(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    assert _writes(usb) == []
    assert "data from" in capsys.readouterr().out


def test_satellites_without_a_fix_and_a_mode_report_count_as_alive(
    machine: dict[str, Path], usb: dict[str, object], gpsd: list[FakeGpsd]
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd(
        [[tty], [tty], Stream([{"class": "WATCH"}, {"class": "TPV", "device": tty, "mode": 1}])]
    )
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    assert _writes(usb) == []


def test_a_report_for_another_device_is_not_this_receivers_data(
    machine: dict[str, Path], usb: dict[str, object], gpsd: list[FakeGpsd]
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], alive("/dev/ttyUSB9"), [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    assert [v for _, v in _writes(usb)] == ["0", "1"]


def test_silent_then_alive_after_one_power_cycle(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None, [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    target = str(usb["device"] / "authorized")  # type: ignore[operator]
    assert _writes(usb) == [(target, "0"), (target, "1")]
    out = capsys.readouterr().out.splitlines()
    steps = [
        "data check:",
        "silent; wrote 0 to",
        "wrote 1 to",
        "re-enumerated",
        "gpsd lists",
        "data check after the cycle: data from",
    ]
    at = -1
    for step in steps:
        later = [n for n, line in enumerate(out) if step in line and n > at]
        assert later, (step, out)
        at = later[0]
    assert not any("park gps-receiver" in line for line in out)
    assert not any(line.startswith("systemctl") for line in _ran(machine))


def test_gpsd_not_listing_the_tty_after_the_cycle_gets_a_gpsdctl_add(
    machine: dict[str, Path], usb: dict[str, object], gpsd: list[FakeGpsd]
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty]], watches=[None, alive(tty)])  # gpsd never lists it again
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    assert any(line.startswith(f"gpsdctl add {tty}") for line in _ran(machine)[2:])


def test_silent_after_the_cycle_exits_1_and_names_the_manual_steps(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None, [tty], None])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 1
    assert len(_writes(usb)) == 2  # one cycle, never a loop
    last = capsys.readouterr().out.splitlines()[-1]
    assert "hammunition hardware park gps-receiver" in last
    assert "hammunition hardware wake gps-receiver" in last


def test_no_authorized_file_falls_back_to_one_restart(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    capsys: pytest.CaptureFixture[str],
) -> None:
    (usb["device"] / "authorized").unlink()  # type: ignore[operator]
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 1
    assert _writes(usb) == []
    restarts = [line for line in _ran(machine) if line.startswith("systemctl try-restart")]
    assert len(restarts) == 1
    assert "no USB power cycle possible" in capsys.readouterr().out


def test_the_walk_stops_at_the_receiver_never_at_the_hub(
    machine: dict[str, Path], usb: dict[str, object], gpsd: list[FakeGpsd]
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None, [tty], alive(tty)])
    gpsd.append(server)
    script.main(_argv(machine, server))
    assert all(not path.startswith(str(usb["hub"]) + "/authorized") for path, _ in _writes(usb))
    assert all("3-5.1/authorized" in path for path, _ in _writes(usb))


def test_a_receiver_directory_without_ids_is_never_replaced_by_its_hub(
    machine: dict[str, Path], usb: dict[str, object], gpsd: list[FakeGpsd]
) -> None:
    """If 3-5.1 had no ids the walk would reach hub 3-5; the interface is not
    the hub's child, so it is refused and the hub is never written."""
    (usb["device"] / "idVendor").unlink()  # type: ignore[operator]
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 1
    assert _writes(usb) == []


@pytest.mark.parametrize(
    "path",
    [
        "/sys/devices/../etc/authorized",
        "/sys/devices/pci0000:00/3-5.1/../3-5/authorized",
        "/sys/devices/pci0000:00/3-5.1/driver/unbind",
        "/sys/devices/pci0000:00/not-a-usb-address/authorized",
        "/sys/devices//3-5.1/authorized",
        "/etc/3-5.1/authorized",
        "/sys/devices/authorized",
    ],
)
def test_the_lexical_guard_refuses_a_bad_path(path: str) -> None:
    with pytest.raises(ValueError):
        script.guard_authorized(path, "/sys")


def test_the_lexical_guard_accepts_the_real_shape() -> None:
    path = "/sys/devices/pci0000:00/0000:00:14.0/usb3/3-5/3-5.1/authorized"
    assert script.guard_authorized(path, "/sys") == path


def test_a_write_never_lands_outside_the_fake_tree(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    tmp_path: Path,
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None, [tty], alive(tty)])
    gpsd.append(server)
    script.main(_argv(machine, server))
    assert _writes(usb)
    for path, _ in _writes(usb):
        assert path.startswith(str(machine["sysfs"].resolve()) + "/devices/")


def test_the_real_write_goes_to_a_real_file(machine: dict[str, Path], tmp_path: Path) -> None:
    target = tmp_path / "authorized"
    target.write_text("1")
    script.write_value(str(target), "0")
    assert target.read_text() == "0"


def test_write_value_does_not_create_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "authorized"
    with pytest.raises(FileNotFoundError):
        script.write_value(str(missing), "0")
    assert not missing.exists()


# ---- the log file beside the journal (issue #177) -------------------------


def test_a_run_writes_its_lines_to_a_0644_log_and_the_next_run_replaces_it(
    machine: dict[str, Path],
) -> None:
    runlog = machine["runlog"]
    runlog.write_text("a previous run\n")
    runlog.chmod(0o600)
    assert script.main(_argv(machine, None)) == 0
    text = runlog.read_text()
    assert "a previous run" not in text
    lines = text.splitlines()
    assert lines[0].startswith("gps-resume run started 20")
    assert "nothing to do" in lines[1]
    assert lines[-1] == "gps-resume run finished: exit 0"
    assert runlog.stat().st_mode & 0o777 == 0o644


def test_the_log_carries_what_the_journal_does(
    machine: dict[str, Path], gpsd: list[FakeGpsd], capsys: pytest.CaptureFixture[str]
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 0
    printed = capsys.readouterr().out.splitlines()
    logged = machine["runlog"].read_text().splitlines()
    assert logged[1:-1] == printed
    assert "gpsdctl remove" in logged[1]


def test_a_log_that_cannot_be_written_never_stops_the_run(
    machine: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    argv = _argv(machine, None)
    argv[argv.index("--log-file") + 1] = str(machine["runlog"].parent / "absent" / "x.log")
    assert script.main(argv) == 0
    assert "nothing to do" in capsys.readouterr().out
    assert script._LOG == []


def test_a_log_path_that_is_a_symlink_is_not_followed(
    machine: dict[str, Path], tmp_path: Path
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    machine["runlog"].symlink_to(victim)
    assert script.main(_argv(machine, None)) == 0
    assert victim.read_text() == "keep"


# ---- issue #446: post-restart re-add, tty re-resolution, power/control, settle, hardening ----


def test_restart_waits_for_control_socket_and_reregisters_receivers(
    machine: dict[str, Path], gpsd: list[FakeGpsd]
) -> None:
    """After systemctl try-restart gpsd.service, wait for gpsd.sock to return,
    re-discover receivers and run gpsdctl add before entering watch()."""
    _receiver(machine["dev"])
    tty0 = str(machine["dev"] / "ttyACM0")
    tty1 = str(machine["dev"] / "ttyACM1")
    control = machine["control"]
    dev = machine["dev"]
    machine["systemctl"].write_text(
        "#!/bin/sh\n"
        f'echo "systemctl $*" >> {machine["log"]}\n'
        f'rm -f "{control}"\n'
        f'"{sys.executable}" -c '
        f"'import os, stat, time; time.sleep(0.1); "
        f'os.mknod("{control}", stat.S_IFSOCK | 0o600)\' &\n'
        f'rm -f "{dev / "gps0"}" "{tty0}"\n'
        f': > "{tty1}"\n'
        f'ln -s ttyACM1 "{dev / "gps0"}"\n'
        "exit 0\n"
    )
    machine["systemctl"].chmod(0o755)
    server = FakeGpsd([[tty0], [], alive(tty1)])
    gpsd.append(server)
    argv = _argv(machine, server, data_window=5.0)
    argv[argv.index("--relist-window") + 1] = "2.0"
    assert script.main(argv) == 0
    ran = _ran(machine)
    assert ran[-2].startswith("systemctl try-restart gpsd.service")
    assert ran[-1].startswith(f"gpsdctl add {tty1}")


def test_restart_skips_reregister_when_control_socket_never_returns(
    machine: dict[str, Path], gpsd: list[FakeGpsd], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fail closed when --control-socket never returns after try-restart, even
    if a local listener on TCP 2947 answers with a SKY report."""
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    control = machine["control"]
    machine["systemctl"].write_text(
        f'#!/bin/sh\necho "systemctl $*" >> {machine["log"]}\nrm -f "{control}"\nexit 0\n'
    )
    machine["systemctl"].chmod(0o755)
    server = FakeGpsd([[tty], [], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 1
    ran = _ran(machine)
    assert ran[-1].startswith("systemctl try-restart gpsd.service")
    assert server.asked == 2  # never entered watch() on an unverified socket
    out = capsys.readouterr().out
    assert "did not reappear" in out
    assert "hammunition hardware park gps-receiver" in out


def test_restart_fails_closed_when_control_socket_is_replaced_by_symlink(
    machine: dict[str, Path],
    gpsd: list[FakeGpsd],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    control = machine["control"]
    real_sock = tmp_path / "other.sock"
    os.mknod(real_sock, stat.S_IFSOCK | 0o600)
    machine["systemctl"].write_text(
        f'#!/bin/sh\necho "systemctl $*" >> {machine["log"]}\n'
        f'rm -f "{control}"\nln -s "{real_sock}" "{control}"\nexit 0\n'
    )
    machine["systemctl"].chmod(0o755)
    server = FakeGpsd([[tty], [], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server, data_window=5.0)) == 1
    assert server.asked == 2
    assert "refused after restart" in capsys.readouterr().out


def test_fallback_restart_in_escalation_reregisters_and_recovers(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
) -> None:
    """When USB cycle is unavailable, fallback try-restart re-adds the receiver
    and repeats watch() so recovery succeeds when gpsd comes back alive."""
    device = usb["device"]
    assert isinstance(device, Path)
    (device / "authorized").unlink()
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty]], watches=[None, alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    ran = _ran(machine)
    assert ran[-2].startswith("systemctl try-restart gpsd.service")
    assert ran[-1].startswith(f"gpsdctl add {tty}")


def test_usb_power_cycle_resolves_reenumerated_tty_via_sysfs_when_link_is_stale(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When authorized=0->1 causes the kernel to assign ttyACM1 while /dev/gps0
    is still dangling on ttyACM0, the script resolves ttyACM1 under the cycled
    USB device's sysfs tree, adds ttyACM1 and watches ttyACM1."""
    _receiver(machine["dev"], 0, "ttyACM0")
    tty0 = str(machine["dev"] / "ttyACM0")
    tty1 = str(machine["dev"] / "ttyACM1")
    iface = usb["iface"]
    assert isinstance(iface, Path)
    writes: list[tuple[str, str]] = []

    def fake_write(path: str, value: str) -> None:
        writes.append((path, value))
        if value == "0":
            (machine["dev"] / "ttyACM0").unlink(missing_ok=True)
        elif value == "1":
            (machine["dev"] / "ttyACM1").write_text("")
            (iface / "tty" / "ttyACM1").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(script, "write_value", fake_write)
    server = FakeGpsd([[tty0], [tty0]], watches=[None, alive(tty1)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    post_cycle = _ran(machine)[2:]
    assert any(line.startswith(f"gpsdctl add {tty1}") for line in post_cycle)
    assert not any(tty0 in line for line in post_cycle)
    out = capsys.readouterr().out
    assert "re-enumerated as ttyACM1" in out


def test_usb_power_cycle_resolves_two_level_usb_serial_tty_and_prefers_original_interface(
    machine: dict[str, Path],
    gpsd: list[FakeGpsd],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Composite USB device with 2-level usb-serial sysfs layout: prefer the
    original interface's new tty (ttyUSB2 under 3-5.1:1.2/ttyUSB2/tty/ttyUSB2)
    instead of a sibling interface's ttyUSB0."""
    sysfs = machine["sysfs"]
    device = sysfs / "devices" / "pci0000:00" / "3-5" / "3-5.1"
    other_iface = device / "3-5.1:1.0"
    gps_iface = device / "3-5.1:1.2"
    (other_iface / "ttyUSB0" / "tty" / "ttyUSB0").mkdir(parents=True)
    (gps_iface / "ttyUSB1").mkdir(parents=True)
    (device / "idVendor").write_text("1546\n")
    (device / "idProduct").write_text("01a9\n")
    (device / "authorized").write_text("1\n")
    tty_class = sysfs / "class" / "tty" / "ttyUSB1"
    tty_class.mkdir(parents=True)
    (tty_class / "device").symlink_to(gps_iface / "ttyUSB1")
    (machine["dev"] / "ttyUSB0").write_text("")
    _receiver(machine["dev"], 0, "ttyUSB1")
    tty1 = str(machine["dev"] / "ttyUSB1")
    tty2 = str(machine["dev"] / "ttyUSB2")

    def fake_write(path: str, value: str) -> None:
        if value == "0":
            (machine["dev"] / "ttyUSB1").unlink(missing_ok=True)
        elif value == "1":
            (machine["dev"] / "ttyUSB2").write_text("")
            (gps_iface / "ttyUSB2" / "tty" / "ttyUSB2").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(script, "write_value", fake_write)
    server = FakeGpsd([[tty1], [tty1]], watches=[None, alive(tty2)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    post_cycle = _ran(machine)[2:]
    assert any(line.startswith(f"gpsdctl add {tty2}") for line in post_cycle)
    assert not any("ttyUSB0" in line for line in post_cycle)


def test_usb_power_cycle_resolves_reenumerated_tty_via_updated_gps_symlink(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _receiver(machine["dev"], 0, "ttyACM0")
    tty0 = str(machine["dev"] / "ttyACM0")
    tty1 = str(machine["dev"] / "ttyACM1")
    iface = usb["iface"]
    assert isinstance(iface, Path)

    def fake_write(path: str, value: str) -> None:
        if value == "0":
            (machine["dev"] / "ttyACM0").unlink(missing_ok=True)
            (machine["dev"] / "gps0").unlink(missing_ok=True)
        elif value == "1":
            (machine["dev"] / "ttyACM1").write_text("")
            (machine["dev"] / "gps0").symlink_to("ttyACM1")
            tty1_sys = machine["sysfs"] / "class" / "tty" / "ttyACM1"
            tty1_sys.mkdir(parents=True, exist_ok=True)
            (tty1_sys / "device").symlink_to(iface)

    monkeypatch.setattr(script, "write_value", fake_write)
    server = FakeGpsd([[tty0], [tty0]], watches=[None, alive(tty1)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    post_cycle = _ran(machine)[2:]
    assert any(line.startswith(f"gpsdctl add {tty1}") for line in post_cycle)


def test_resolve_cycled_tty_rejects_stale_link_pointing_to_other_usb_device(
    machine: dict[str, Path], usb: dict[str, object]
) -> None:
    """If another USB device claims ttyACM0 while /dev/gps0 is still stale,
    resolve_cycled_tty must reject ttyACM0 and return the cycled device's ttyACM1."""
    sysfs = machine["sysfs"]
    other_dev = sysfs / "devices" / "pci0000:00" / "3-5" / "3-5.2"
    other_iface = other_dev / "3-5.2:1.0"
    other_iface.mkdir(parents=True)
    (other_dev / "idVendor").write_text("1234\n")
    (other_dev / "idProduct").write_text("5678\n")
    (other_dev / "authorized").write_text("1\n")
    tty0_link = sysfs / "class" / "tty" / "ttyACM0" / "device"
    tty0_link.unlink()
    tty0_link.symlink_to(other_iface)

    iface = usb["iface"]
    cycled_dev = usb["device"]
    assert isinstance(iface, Path) and isinstance(cycled_dev, Path)
    (iface / "tty" / "ttyACM1").mkdir(parents=True)
    _receiver(machine["dev"], 0, "ttyACM0")
    (machine["dev"] / "ttyACM1").write_text("")

    resolved = script.resolve_cycled_tty(
        str(machine["dev"] / "gps0"),
        str(cycled_dev),
        machine["dev"],
        str(sysfs),
        preferred_iface=iface.name,
    )
    assert resolved == str(machine["dev"] / "ttyACM1")


def test_usb_power_cycle_restores_power_control_on(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    capsys: pytest.CaptureFixture[str],
) -> None:
    device = usb["device"]
    assert isinstance(device, Path)
    power_dir = device / "power"
    power_dir.mkdir()
    power_ctrl = power_dir / "control"
    power_ctrl.write_text("auto\n")

    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None, [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    auth = str(device / "authorized")
    assert _writes(usb) == [(auth, "0"), (auth, "1"), (str(power_ctrl), "on")]
    assert f"wrote on to {power_ctrl}" in capsys.readouterr().out


def test_power_control_write_error_is_logged_and_recovery_continues(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    device = usb["device"]
    assert isinstance(device, Path)
    power_ctrl = device / "power" / "control"
    power_ctrl.parent.mkdir()
    power_ctrl.write_text("auto\n")
    node = machine["dev"] / "ttyACM0"

    def flaky_write(path: str, value: str) -> None:
        if path.endswith("power/control"):
            raise PermissionError("read-only sysfs")
        if value == "0":
            node.unlink(missing_ok=True)
        else:
            node.write_text("")

    monkeypatch.setattr(script, "write_value", flaky_write)
    _receiver(machine["dev"])
    tty = str(node)
    server = FakeGpsd([[tty], [tty], None, [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    assert f"writing {power_ctrl} failed" in capsys.readouterr().out


def test_power_control_symlink_is_refused_by_guard(
    machine: dict[str, Path],
    usb: dict[str, object],
    gpsd: list[FakeGpsd],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    device = usb["device"]
    assert isinstance(device, Path)
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    power_dir = device / "power"
    power_dir.mkdir()
    (power_dir / "control").symlink_to(victim)

    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], None, [tty], alive(tty)])
    gpsd.append(server)
    assert script.main(_argv(machine, server)) == 0
    assert all("power/control" not in p for p, _ in _writes(usb))
    assert victim.read_text() == "untouched"
    assert "skipping power/control" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("path", "leaf"),
    [
        ("/sys/devices/pci0000:00/3-5.1/power/control", "authorized"),
        ("/sys/devices/pci0000:00/3-5.1/authorized", "power/control"),
        ("/sys/devices/pci0000:00/3-5.1/driver/unbind", "driver/unbind"),
        ("/sys/devices/pci0000:00/3-5.1/../3-5/power/control", "power/control"),
        ("/sys/devices/pci0000:00/not-usb/power/control", "power/control"),
        ("/sys/devices/power/control", "power/control"),
        ("/etc/3-5.1/power/control", "power/control"),
    ],
)
def test_guard_sysfs_leaf_refuses_bad_paths_and_leaves(path: str, leaf: str) -> None:
    with pytest.raises(ValueError):
        script.guard_sysfs_leaf(path, "/sys", leaf)


def test_guard_sysfs_leaf_accepts_power_control_and_refuses_symlink_dir(tmp_path: Path) -> None:
    good = "/sys/devices/pci0000:00/3-5/3-5.1/power/control"
    assert script.guard_sysfs_leaf(good, "/sys", "power/control") == good
    sysfs = tmp_path / "sys"
    dev_dir = sysfs / "devices" / "pci0000:00" / "3-5.1"
    dev_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "control").write_text("auto")
    (dev_dir / "power").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        script.guard_sysfs_leaf(str(dev_dir / "power" / "control"), str(sysfs), "power/control")


def test_settle_window_catches_late_appearing_receiver(
    machine: dict[str, Path], gpsd: list[FakeGpsd], capsys: pytest.CaptureFixture[str]
) -> None:
    tty = str(machine["dev"] / "ttyACM0")
    server = FakeGpsd([[tty], [tty], alive(tty)])
    gpsd.append(server)

    def appear() -> None:
        time.sleep(0.15)
        _receiver(machine["dev"], 0, "ttyACM0")

    worker = threading.Thread(target=appear, daemon=True)
    worker.start()
    try:
        assert script.main(_argv(machine, server, data_window=5.0, settle_window=2.0)) == 0
    finally:
        worker.join(timeout=2.0)
    assert [line.split()[:3] for line in _ran(machine)] == [
        ["gpsdctl", "remove", tty],
        ["gpsdctl", "add", tty],
    ]
    assert "during settle window" in capsys.readouterr().out


def test_settle_window_exits_0_without_waking_when_no_receiver_appears(
    machine: dict[str, Path], usb: dict[str, object], capsys: pytest.CaptureFixture[str]
) -> None:
    start = time.monotonic()
    assert script.main(_argv(machine, None, settle_window=0.1)) == 0
    elapsed = time.monotonic() - start
    assert elapsed < 1.5
    assert _ran(machine) == []
    assert _writes(usb) == []
    assert "nothing to do" in capsys.readouterr().out


def test_default_settle_window_is_three_seconds(
    machine: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_windows: list[float] = []

    def fake_wait(predicate: object, window: float, *, interval: float = 0.2) -> bool:
        seen_windows.append(window)
        return False

    monkeypatch.setattr(script, "wait_for", fake_wait)
    argv = [
        "--dev",
        str(machine["dev"]),
        "--control-socket",
        str(machine["control"]),
        "--log-file",
        str(machine["runlog"]),
    ]
    assert script.main(argv) == 0
    assert seen_windows == [3.0]


def test_control_socket_symlink_and_regular_file_are_refused(
    machine: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _receiver(machine["dev"])
    real_sock = tmp_path / "real.sock"
    os.mknod(real_sock, stat.S_IFSOCK | 0o600)
    machine["control"].unlink()
    machine["control"].symlink_to(real_sock)
    assert script.main(_argv(machine, None)) == 1
    assert _ran(machine) == []
    assert "is a symlink" in capsys.readouterr().out

    machine["control"].unlink()
    machine["control"].write_text("not a socket")
    assert script.main(_argv(machine, None)) == 1
    assert _ran(machine) == []
    assert "is not a socket" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("uid", "mode", "expected_ok", "fragment"),
    [
        (0, stat.S_IFSOCK | 0o600, True, "ok"),
        (1000, stat.S_IFSOCK | 0o600, False, "owned by uid 1000"),
        (0, stat.S_IFSOCK | 0o660, False, "writable by group or others"),
        (0, stat.S_IFSOCK | 0o602, False, "writable by group or others"),
    ],
)
def test_control_socket_root_checks_owner_and_write_bits(
    monkeypatch: pytest.MonkeyPatch,
    uid: int,
    mode: int,
    expected_ok: bool,
    fragment: str,
) -> None:
    fake_stat = os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "lstat", lambda _p: fake_stat)
    ok, reason = script.control_socket_status("/run/gpsd.sock")
    assert ok is expected_ok
    assert fragment in reason


def test_is_device_node_rejects_regular_file_fifo_and_symlink_on_real_dev(
    tmp_path: Path,
) -> None:
    reg = tmp_path / "ttyACM0"
    reg.write_text("")
    assert script._is_device_node(reg, Path("/dev")) is False
    assert script._is_device_node(reg, tmp_path) is True

    link = tmp_path / "ttyACM1"
    link.symlink_to(reg)
    assert script._is_device_node(link, tmp_path) is False

    fifo = tmp_path / "ttyACM2"
    os.mkfifo(fifo)
    assert script._is_device_node(fifo, tmp_path) is False


def test_write_value_refuses_symlink_and_fifo(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    link = tmp_path / "authorized"
    link.symlink_to(victim)
    with pytest.raises(OSError):
        script.write_value(str(link), "0")
    assert victim.read_text() == "keep"

    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        script.write_value(str(fifo), "0")


def test_log_sanitizes_control_characters(
    machine: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    script.open_log(str(machine["runlog"]))
    try:
        script.log("hello\nforged\r\x1b[31m\u0085a\u2028b\u2029world")
    finally:
        script.close_log()
    printed = capsys.readouterr().out.splitlines()
    logged = machine["runlog"].read_text().splitlines()
    assert len(printed) == 1
    assert len(logged) == 1
    for bad in ("\x1b", "\r", "\u0085", "\u2028", "\u2029"):
        assert bad not in printed[0]
        assert bad not in logged[0]


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--settle-window", "-1"],
        ["--settle-window", "nan"],
        ["--settle-window", "inf"],
        ["--timeout", "0"],
        ["--gpsd-port", "70000"],
    ],
)
def test_cli_rejects_invalid_bounds(bad_args: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        script.main(bad_args)
    assert excinfo.value.code != 0


def test_deeply_nested_json_does_not_crash_devices_or_watch() -> None:
    """Finding 2 (P1): 10,000 nested JSON arrays fit inside the 64 KiB line cap
    and raise RecursionError in json.loads(); devices() and watch() must catch
    it and keep reading without crashing."""
    nested = (b"[" * 10000) + (b"]" * 10000) + b"\n"

    def _serve_raw(payloads: list[bytes]) -> tuple[socket.socket, int, threading.Thread]:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]

        def _worker() -> None:
            for body in payloads:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    conn.recv(1024)
                    conn.sendall(body)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return srv, port, thread

    valid_devices = b'{"class":"DEVICES","devices":[{"path":"/dev/ttyACM0"}]}\n'
    valid_sky = b'{"class":"SKY","device":"/dev/ttyACM0","satellites":[]}\n'
    srv, port, thread = _serve_raw([nested + valid_devices, nested, nested + valid_sky, nested])
    try:
        assert script.devices("127.0.0.1", port, 2.0) == ["/dev/ttyACM0"]
        assert script.devices("127.0.0.1", port, 2.0) is None
        seen = script.watch("127.0.0.1", port, {0: {"/dev/ttyACM0"}}, 2.0)
        assert 0 in seen
        assert script.watch("127.0.0.1", port, {0: {"/dev/ttyACM0"}}, 0.5) == {}
    finally:
        srv.close()
        thread.join(timeout=5.0)


def test_resolve_cycled_tty_rejects_unproven_link_when_sysfs_device_link_is_absent(
    machine: dict[str, Path], usb: dict[str, object]
) -> None:
    """Finding 3 (F1): if /dev/gps0 points to an existing ttyACM0 whose
    /sys/class/tty/ttyACM0/device link is absent, resolve_cycled_tty() must
    fail closed on the unproven symlink and fall through to <usb_dir> sysfs
    discovery (or return None when none exists under <usb_dir>)."""
    sysfs = machine["sysfs"]
    (sysfs / "class" / "tty" / "ttyACM0" / "device").unlink()
    iface = usb["iface"]
    cycled_dev = usb["device"]
    assert isinstance(iface, Path) and isinstance(cycled_dev, Path)
    _receiver(machine["dev"], 0, "ttyACM0")

    # No tty under <usb_dir>: must fail closed (None), never accept unproven ttyACM0.
    assert (
        script.resolve_cycled_tty(
            str(machine["dev"] / "gps0"),
            str(cycled_dev),
            machine["dev"],
            str(sysfs),
            preferred_iface=iface.name,
        )
        is None
    )

    # Once <usb_dir> exposes ttyACM1 in sysfs and dev, select ttyACM1.
    (iface / "tty" / "ttyACM1").mkdir(parents=True)
    (machine["dev"] / "ttyACM1").write_text("")
    assert script.resolve_cycled_tty(
        str(machine["dev"] / "gps0"),
        str(cycled_dev),
        machine["dev"],
        str(sysfs),
        preferred_iface=iface.name,
    ) == str(machine["dev"] / "ttyACM1")


def test_log_and_devices_handle_unpaired_utf16_surrogates(
    machine: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding R2-2 (E1): unpaired UTF-16 surrogates from JSON escapes (\\ud800)
    must not raise UnicodeEncodeError in log() / print()."""
    buf = io.BytesIO()
    strict_stdout = io.TextIOWrapper(buf, encoding="utf-8", errors="strict")
    monkeypatch.setattr(sys, "stdout", strict_stdout)

    script.open_log(str(machine["runlog"]))
    try:
        script.log("device=/dev/ttyACM0\ud800")
    finally:
        script.close_log()
    strict_stdout.flush()
    printed = buf.getvalue().decode("utf-8")
    assert "device=/dev/ttyACM0" in printed
    assert "\ud800" not in printed

    # End-to-end with a raw DEVICES reply carrying \ud800 in a device path.
    _receiver(machine["dev"])
    tty = str(machine["dev"] / "ttyACM0")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    responses = [
        json.dumps({"class": "DEVICES", "devices": [{"path": tty}]}).encode() + b"\r\n",
        b'{"class":"DEVICES","devices":[{"path":"/dev/ttyACM0\\ud800"}]}\r\n',
        json.dumps({"class": "SKY", "device": tty, "satellites": []}).encode() + b"\r\n",
    ]
    held: list[socket.socket] = []

    def _serve() -> None:
        for idx, body in enumerate(responses):
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.recv(1024)
            conn.sendall(body)
            if idx == 2:
                held.append(conn)
            else:
                conn.close()

    worker = threading.Thread(target=_serve, daemon=True)
    worker.start()
    try:
        argv = _argv(machine, None, data_window=5.0)
        argv[argv.index("--gpsd-port") + 1] = str(port)
        assert script.main(argv) == 0
    finally:
        srv.close()
        worker.join(timeout=5.0)
        for conn in held:
            conn.close()
    strict_stdout.flush()
    assert "gpsd reports 1 device(s):" in buf.getvalue().decode("utf-8")


def test_run_handles_invalid_utf8_subprocess_output() -> None:
    """Finding R2-3 (S1): invalid UTF-8 bytes from a helper subprocess must not
    raise UnicodeDecodeError."""
    ok, detail = script.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.stderr.buffer.write(b'\\xff\\xfeerr\\n'); sys.exit(1)",
        ],
        {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    assert ok is False
    assert "err" in detail
    assert "\ufffd" in detail
