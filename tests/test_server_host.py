"""Server updates card: the root helper script, the app side, and the routes."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from test_new_sections import FakeUSC  # noqa: E402

from usc_alarm import server_host  # noqa: E402
from usc_alarm.storage import Storage  # noqa: E402
from usc_alarm.web import create_app  # noqa: E402

REPO = Path(__file__).parent.parent
SCRIPT = REPO / "deploy" / "usc-alarm-host.sh"
SHELL = shutil.which("dash") or "/bin/sh"


class _Box:
    """A fake server: requests dir, apt conf, /run, log and stub commands."""

    def __init__(self, test: unittest.TestCase, *, apt_fails_on: str = ""):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.data = root / "data"
        self.requests = self.data / "host-requests"
        self.requests.mkdir(parents=True)
        self.apt_conf = root / "apt.conf.d"
        self.apt_conf.mkdir()
        self.run = root / "run"
        self.run.mkdir()
        self.log = root / "host.log"
        self.calls = root / "calls"
        self.bin = root / "bin"
        self.bin.mkdir()
        for name in ("apt-get", "systemctl", "unattended-upgrade"):
            fail = (
                f'case "$*" in *" {apt_fails_on}"*) exit 100;; esac\n'
                if name == "apt-get" and apt_fails_on else ""
            )
            stub = self.bin / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n{fail}exit 0\n')
            stub.chmod(0o755)
        self.paths = server_host.HostPaths(
            systemd=root / "systemd", apt_conf=self.apt_conf, run=self.run, log=self.log,
            auto_stamp=root / "stamp", updates_available=root / "updates-available",
            unattended_bin=self.bin / "unattended-upgrade",
        )

    def ask(self, *names: str) -> None:
        server_host.request(self.data, *names)

    def helper(self, target: Path | None = None) -> subprocess.CompletedProcess:
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "USC_ALARM_APT_CONF_DIR": str(self.apt_conf),
            "USC_ALARM_RUN_DIR": str(self.run),
            "USC_ALARM_HOST_LOG": str(self.log),
        }
        result = subprocess.run(
            [SHELL, str(SCRIPT), str(target or self.requests)],
            env=env, capture_output=True, text=True,
        )
        with self.log.open("a") as handle:  # systemd appends stdout to the log
            handle.write(result.stdout)
        return result

    def called(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []


class HelperScriptTest(unittest.TestCase):
    def test_upgrade_without_reboot_needed(self):
        box = _Box(self)
        box.ask("upgrade-reboot")
        box.helper()
        calls = box.called()
        self.assertTrue(calls[0].startswith("apt-get -o DPkg::Lock::Timeout=600 update"))
        self.assertIn("--with-new-pkgs upgrade", calls[1])
        self.assertEqual(calls[2], "apt-get -y autoremove")
        self.assertFalse([c for c in calls if c.startswith("systemctl")])
        self.assertEqual(list(box.requests.iterdir()), [])
        log = box.log.read_text()
        self.assertIn("== finished: upgrade ok", log)
        self.assertIn("== note: no reboot needed", log)

    def test_upgrade_reboots_when_ubuntu_asks(self):
        box = _Box(self)
        (box.run / "reboot-required").write_text("*** System restart required ***\n")
        box.ask("upgrade-reboot")
        box.helper()
        self.assertEqual(box.called()[-1], "systemctl reboot")

    def test_plain_upgrade_never_reboots(self):
        box = _Box(self)
        (box.run / "reboot-required").write_text("x")
        box.ask("upgrade")
        box.helper()
        self.assertFalse([c for c in box.called() if c.startswith("systemctl")])

    def test_failed_upgrade_does_not_reboot(self):
        box = _Box(self, apt_fails_on="upgrade")
        (box.run / "reboot-required").write_text("x")
        box.ask("upgrade-reboot")
        box.helper()
        self.assertFalse([c for c in box.called() if c.startswith("systemctl")])
        self.assertIn("== finished: upgrade failed 100", box.log.read_text())

    def test_reboot(self):
        box = _Box(self)
        box.ask("reboot")
        box.helper()
        self.assertEqual(box.called(), ["systemctl reboot"])
        self.assertEqual(list(box.requests.iterdir()), [])

    def test_auto_settings_round_trip_through_status(self):
        box = _Box(self)
        (box.apt_conf / "20auto-upgrades").write_text(
            'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n'
        )
        status = server_host.status(box.data, REPO, box.paths)
        self.assertTrue(status.auto_updates)
        self.assertFalse(status.auto_reboot)

        box.ask("autoupdate-off", "autoreboot-on")
        box.helper()
        status = server_host.status(box.data, REPO, box.paths)
        self.assertFalse(status.auto_updates)
        self.assertTrue(status.auto_reboot)
        self.assertEqual(status.auto_reboot_time, "11:00")

        box.ask("autoupdate-on", "autoreboot-off")
        box.helper()
        status = server_host.status(box.data, REPO, box.paths)
        self.assertTrue(status.auto_updates)
        self.assertFalse(status.auto_reboot)
        self.assertFalse(status.busy)
        # unattended-upgrades was already there, so nothing was installed.
        self.assertEqual(box.called(), [])

    def test_symlinked_requests_dir_is_refused(self):
        box = _Box(self)
        elsewhere = box.data / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "reboot").write_text("x")
        link = box.data / "linked"
        link.symlink_to(elsewhere)
        result = box.helper(link)
        self.assertEqual(result.returncode, 1)
        self.assertTrue((elsewhere / "reboot").exists())
        self.assertEqual(box.called(), [])

    def test_unknown_files_are_ignored(self):
        box = _Box(self)
        (box.requests / "rm-rf").write_text("x")
        box.helper()
        self.assertEqual(box.called(), [])
        self.assertTrue((box.requests / "rm-rf").exists())

    @unittest.skipIf(os.geteuid() == 0, "root can always delete")
    def test_request_that_cannot_be_removed_does_nothing(self):
        box = _Box(self)
        box.ask("reboot")
        box.requests.chmod(0o555)
        self.addCleanup(box.requests.chmod, 0o755)
        result = box.helper()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(box.called(), [])

    def test_log_is_kept_small(self):
        box = _Box(self)
        box.log.write_text("x" * 300_000)
        box.ask("autoreboot-on")
        box.helper()
        self.assertLess(box.log.stat().st_size, 1000)


class AppSideTest(unittest.TestCase):
    def setUp(self):
        self.box = _Box(self)

    def test_request_writes_outside_then_moves_in_and_clears_opposite(self):
        self.box.ask("autoreboot-off")
        self.box.ask("autoreboot-on")
        self.assertEqual(sorted(p.name for p in self.box.requests.iterdir()), ["autoreboot-on"])
        self.assertEqual(list(self.box.data.glob(".*.tmp")), [])
        with self.assertRaises(ValueError):
            server_host.request(self.box.data, "../../etc/passwd")

    def test_prepare_clears_leftovers(self):
        self.box.ask("reboot", "upgrade")
        server_host.prepare(self.box.data)
        self.assertEqual(list(self.box.requests.iterdir()), [])

    def test_status_busy_running_and_stale(self):
        status = server_host.status(self.box.data, REPO, self.box.paths)
        self.assertFalse(status.ready)
        self.assertFalse(status.busy)
        self.assertFalse(status.auto_updates)

        self.box.ask("upgrade")
        self.assertTrue(server_host.status(self.box.data, REPO, self.box.paths).busy)
        server_host.prepare(self.box.data)

        now = datetime.now(timezone.utc)
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        self.box.log.write_text(f"{now.strftime(fmt)} == start: upgrade\nGet:1 http://…\n")
        status = server_host.status(self.box.data, REPO, self.box.paths)
        self.assertTrue(status.busy)
        self.assertEqual(status.running, "upgrade")
        self.assertIn("Get:1 http://…", status.log_tail)

        old = now - timedelta(hours=2)
        self.box.log.write_text(f"{old.strftime(fmt)} == start: upgrade\n")
        self.assertFalse(server_host.status(self.box.data, REPO, self.box.paths).busy)

        self.box.log.write_text(f"{now.strftime(fmt)} == start: reboot\n")
        self.assertFalse(server_host.status(self.box.data, REPO, self.box.paths).busy)

    def test_status_reads_ubuntu_files(self):
        paths = self.box.paths
        (paths.run / "reboot-required").write_text("x")
        (paths.run / "reboot-required.pkgs").write_text("linux-image-generic\nlibc6\nlibc6\n")
        paths.updates_available.write_text("\n12 updates can be applied immediately.\n")
        paths.auto_stamp.write_text("")
        status = server_host.status(self.box.data, REPO, paths)
        self.assertEqual(status.reboot_needed, ["libc6", "linux-image-generic"])
        self.assertEqual(status.updates_available, "12 updates can be applied immediately.")
        self.assertIsNotNone(status.last_auto_run)
        self.assertFalse(status.auto_updates)  # installed, but not switched on

        paths.unattended_bin.unlink()
        self.assertIsNone(server_host.status(self.box.data, REPO, paths).auto_updates)

        (paths.systemd / "paths.target.wants").mkdir(parents=True)
        (paths.systemd / "paths.target.wants" / "usc-alarm-host.path").write_text("")
        self.assertTrue(server_host.status(self.box.data, REPO, paths).ready)

    def test_setup_command_installs_root_copies_with_real_paths(self):
        command = server_host.setup_command(
            Path("/opt/usc-schedule-alarm"), Path("/opt/usc-schedule-alarm/data")
        )
        self.assertIn(
            "sudo install -m 755 -o root -g root "
            "/opt/usc-schedule-alarm/deploy/usc-alarm-host.sh /usr/local/sbin/usc-alarm-host",
            command,
        )
        self.assertIn("systemctl disable --now usc-alarm-reboot.path", command)
        self.assertTrue(command.endswith("sudo systemctl enable --now usc-alarm-host.path"))
        for kind in ("path", "service"):
            sed = re.search(
                rf"sed '([^']+)' /opt/usc-schedule-alarm/deploy/usc-alarm-host\.{kind}", command
            )
            self.assertTrue(sed, command)
            out = subprocess.run(
                ["sed", sed.group(1), str(REPO / "deploy" / f"usc-alarm-host.{kind}")],
                check=True, capture_output=True, text=True,
            ).stdout
            self.assertNotIn("@DATA_DIR@", out)
            self.assertIn("/opt/usc-schedule-alarm/data/host-requests", out)

    def test_service_runs_only_the_root_owned_copy(self):
        service = (REPO / "deploy" / "usc-alarm-host.service").read_text()
        execs = [l for l in service.splitlines() if l.startswith("Exec")]
        self.assertEqual(execs, ["ExecStart=/usr/local/sbin/usc-alarm-host @DATA_DIR@/host-requests"])
        path = (REPO / "deploy" / "usc-alarm-host.path").read_text()
        self.assertIn("DirectoryNotEmpty=@DATA_DIR@/host-requests", path)
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        self.assertEqual(
            subprocess.run([SHELL, "-n", str(SCRIPT)], capture_output=True).returncode, 0
        )
        script = SCRIPT.read_text()
        for name in server_host.REQUESTS:
            self.assertIn(f"take {name}", script)


class RootPageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.storage = Storage(self.data / "a.db")
        self.addCleanup(self.storage.close)
        self.app = create_app(storage=self.storage, usc_client=FakeUSC(), start_poller=False)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.client.get("/login").close()
        self.post("/register", {"username": "hostroot", "email": "h@example.com",
                                "password": "password123", "confirm_password": "password123"})
        self.asked = []
        for target, value in (
            ("request", lambda data_dir, *names: self.asked.append(names)),
        ):
            patcher = patch.object(server_host, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ready = patch.object(server_host, "watcher_enabled", return_value=True)

    def post(self, url, data, client=None):
        client = client or self.client
        with client.session_transaction() as sess:
            token = sess.get("csrf_token", "")
        response = client.post(url, data={**data, "csrf_token": token})
        response.close()
        return response

    def page(self):
        response = self.client.get("/root")
        html = response.get_data(as_text=True)
        response.close()
        return html

    def test_setup_box_until_installed(self):
        with patch.object(server_host, "watcher_enabled", return_value=False):
            html = self.page()
            self.assertIn("Needs setup", html)
            self.assertIn(f"{self.data.resolve()}#g", html)
            self.assertNotIn("Install updates now", html)
            self.post("/root/action", {"action": "os-upgrade"})
            self.post("/root/action", {"action": "reboot", "confirm": "REBOOT"})
        self.assertEqual(self.asked, [])

    def test_server_controls_appear_once_and_only_in_their_card(self):
        for ready in (False, True):
            with patch.object(server_host, "watcher_enabled", return_value=ready):
                html = self.page()
            card = html[html.index('id="server"'):html.index('id="memory"')]
            for needle in ("One-time setup", 'id="reboot_confirm"', 'value="reboot"'):
                self.assertEqual(html.count(needle), card.count(needle), needle)
            self.assertEqual(html.count("One-time setup"), 0 if ready else 1)
            self.assertEqual(html.count('id="reboot_confirm"'), 1 if ready else 0)

    def test_runtime_card_still_shows_host_details(self):
        html = self.page()
        self.assertIn("Host uptime", html)
        self.assertIn("Server updates", html)

    def test_actions_send_the_right_requests(self):
        with self.ready:
            self.assertIn("Install updates now", self.page())
            self.post("/root/action", {"action": "os-upgrade", "reboot_if_needed": "1"})
            self.post("/root/action", {"action": "os-upgrade"})
            self.post("/root/action", {"action": "autoupdate", "value": "on"})
            self.post("/root/action", {"action": "autoreboot", "value": "off"})
            self.post("/root/action", {"action": "reboot", "confirm": "nope"})
            self.post("/root/action", {"action": "reboot", "confirm": "reboot"})
        self.assertEqual(self.asked, [
            ("upgrade-reboot",), ("upgrade",), ("autoupdate-on",),
            ("autoreboot-off",), ("reboot",),
        ])
        events = [e.message for e in self.storage.list_events(limit=10)]
        self.assertIn("Server reboot requested.", events)
        self.assertIn("Automatic reboots turned off.", events)

    def test_only_root(self):
        student = self.storage.create_user("host-student", "password123")
        other = self.app.test_client()
        other.get("/login").close()
        with other.session_transaction() as sess:
            sess["user_id"] = student.id
        with self.ready:
            response = self.post("/root/action", {"action": "reboot", "confirm": "REBOOT"}, other)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.asked, [])

    def test_startup_prepares_requests_dir(self):
        folder = self.data / "host-requests"
        folder.mkdir()
        (folder / "reboot").write_text("old")
        from usc_alarm import audit_log
        app = create_app(storage=self.storage, usc_client=FakeUSC(), start_poller=True)
        app.poller.stop()
        audit_log.uninstall()
        self.assertTrue(folder.is_dir())
        self.assertEqual(list(folder.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
