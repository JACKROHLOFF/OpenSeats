"""Server maintenance from the Root page: OS updates, auto-updates, reboot.

The service runs unprivileged with ``NoNewPrivileges``, so it can't use sudo.
Instead it drops a request file with a fixed name into
``data/host-requests``. A root-owned systemd path unit
(``deploy/usc-alarm-host.path``) notices and runs a root-owned copy of
``deploy/usc-alarm-host.sh``, which only knows the requests in ``REQUESTS``.
The admin installs that helper once over SSH, using ``setup_command``.

Everything else here only reads world-readable system files to show status.
"""

from __future__ import annotations

import re
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REQUESTS_DIRNAME = "host-requests"
REQUESTS = frozenset({
    "upgrade", "upgrade-reboot", "reboot",
    "autoupdate-on", "autoupdate-off", "autoreboot-on", "autoreboot-off",
})
OPPOSITE = {
    "autoupdate-on": "autoupdate-off", "autoupdate-off": "autoupdate-on",
    "autoreboot-on": "autoreboot-off", "autoreboot-off": "autoreboot-on",
}
UNIT = "usc-alarm-host"
HELPER = Path("/usr/local/sbin/usc-alarm-host")
OLD_REBOOT_UNIT = "usc-alarm-reboot"  # 1.11.1's reboot-only watcher
RUNNING_STALE_SECONDS = 65 * 60  # usc-alarm-host.service times out after 1 h


@dataclass(frozen=True)
class HostPaths:
    systemd: Path = Path("/etc/systemd/system")
    apt_conf: Path = Path("/etc/apt/apt.conf.d")
    run: Path = Path("/run")
    log: Path = Path("/var/log/usc-alarm-host.log")
    auto_stamp: Path = Path("/var/lib/apt/periodic/unattended-upgrades-stamp")
    updates_available: Path = Path("/var/lib/update-notifier/updates-available")
    unattended_bin: Path = Path("/usr/bin/unattended-upgrade")


PATHS = HostPaths()


@dataclass
class HostStatus:
    ready: bool
    setup_command: str
    busy: bool = False
    running: str = ""
    reboot_needed: list[str] | None = None
    updates_available: str = ""
    auto_updates: bool | None = None
    auto_reboot: bool = False
    auto_reboot_time: str = ""
    timezone: str = ""
    last_auto_run: datetime | None = None
    log_tail: list[str] = field(default_factory=list)


def requests_dir(data_dir: Path) -> Path:
    return Path(data_dir) / REQUESTS_DIRNAME


def watcher_enabled(paths: HostPaths | None = None) -> bool:
    """True once ``systemctl enable usc-alarm-host.path`` has been run."""

    paths = paths or PATHS
    return (paths.systemd / "paths.target.wants" / f"{UNIT}.path").exists()


def setup_command(app_root: Path, data_dir: Path) -> str:
    """The one-time command (run over SSH) that installs the helper."""

    data = str(Path(data_dir).resolve())
    deploy = Path(app_root) / "deploy"
    old = PATHS.systemd / OLD_REBOOT_UNIT
    steps = [
        # Retire the reboot-only watcher from 1.11.1 if it was installed.
        f"(sudo systemctl disable --now {OLD_REBOOT_UNIT}.path 2>/dev/null;"
        f" sudo rm -f {old}.path {old}.service)",
        f"sudo install -m 755 -o root -g root"
        f" {shlex.quote(str(deploy / f'{UNIT}.sh'))} {HELPER}",
    ]
    for kind in ("path", "service"):
        steps.append(
            f"sed 's#@DATA_DIR@#{data}#g' {shlex.quote(str(deploy / f'{UNIT}.{kind}'))}"
            f" | sudo tee {PATHS.systemd / f'{UNIT}.{kind}'} >/dev/null"
        )
    steps.append("sudo systemctl daemon-reload")
    steps.append(f"sudo systemctl enable --now {UNIT}.path")
    return " && ".join(steps)


def prepare(data_dir: Path) -> None:
    """At startup: make sure the requests folder exists and drop leftovers.

    A request only survives if the helper wasn't installed or running when it
    was made; acting on it later (say, right after setup) would surprise the
    admin, so it is cleared.
    """

    folder = requests_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    for name in REQUESTS:
        (folder / name).unlink(missing_ok=True)


def request(data_dir: Path, *names: str) -> None:
    """Hand one or more requests to the root helper."""

    for name in names:
        if name not in REQUESTS:
            raise ValueError(f"unknown host request {name!r}")
    folder = requests_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat() + "\n"
    for name in names:
        if name in OPPOSITE:
            (folder / OPPOSITE[name]).unlink(missing_ok=True)
        # Write next to the folder, not in it: the helper starts as soon as
        # the folder isn't empty.
        temp = Path(data_dir) / f".{name}.tmp"
        temp.write_text(stamp, encoding="utf-8")
        temp.replace(folder / name)


def _apt_setting(conf_dir: Path, key: str) -> str | None:
    """Value apt would use for ``key`` (later files win, like apt itself)."""

    pattern = re.compile(rf'^\s*{re.escape(key)}\s+"([^"]*)"\s*;', re.MULTILINE)
    value = None
    try:
        files = sorted(p for p in conf_dir.iterdir() if p.is_file())
    except OSError:
        return None
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in pattern.finditer(text):
            value = match.group(1)
    return value


def _tail(path: Path, lines: int = 40) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 16384))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def status(data_dir: Path, app_root: Path, paths: HostPaths | None = None) -> HostStatus:
    paths = paths or PATHS
    result = HostStatus(
        ready=watcher_enabled(paths),
        setup_command=setup_command(app_root, data_dir),
        timezone=time.strftime("%Z"),
    )
    folder = requests_dir(data_dir)
    try:
        result.busy = any(p.name in REQUESTS for p in folder.iterdir())
    except OSError:
        pass

    log = _tail(paths.log)
    result.log_tail = log
    markers = [line for line in log if " == " in line]
    if markers and " == start: " in markers[-1]:
        stamp, _, task = markers[-1].partition(" == start: ")
        try:
            started = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            started = None
        # A reboot never logs "finished", and the unit gives up after an hour,
        # so neither leaves the card stuck on "working".
        fresh = started is not None and (
            datetime.now(timezone.utc) - started
        ).total_seconds() < RUNNING_STALE_SECONDS
        if task != "reboot" and fresh:
            result.busy = True
            result.running = task

    if (paths.run / "reboot-required").exists():
        try:
            names = (paths.run / "reboot-required.pkgs").read_text(encoding="utf-8").split()
        except OSError:
            names = []
        result.reboot_needed = sorted(set(names))

    try:
        lines = paths.updates_available.read_text(encoding="utf-8").splitlines()
        first = next((l.strip() for l in lines if l.strip()), "")
        # Ubuntu writes "0 updates can be applied immediately." when there are none.
        result.updates_available = "" if first.startswith("0 ") else first
    except OSError:
        pass

    if paths.unattended_bin.exists():
        value = _apt_setting(paths.apt_conf, "APT::Periodic::Unattended-Upgrade")
        result.auto_updates = value not in (None, "0", "")
    result.auto_reboot = (
        _apt_setting(paths.apt_conf, "Unattended-Upgrade::Automatic-Reboot") or ""
    ).lower() in ("true", "1", "yes")
    result.auto_reboot_time = (
        _apt_setting(paths.apt_conf, "Unattended-Upgrade::Automatic-Reboot-Time") or "now"
    )
    try:
        result.last_auto_run = datetime.fromtimestamp(
            paths.auto_stamp.stat().st_mtime, timezone.utc
        )
    except OSError:
        pass
    return result
