"""The audit download carries the code that is running, says truthfully whether
it is the released code, and never carries anything private."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from usc_alarm import audit_log, source_snapshot, updater  # noqa: E402
from usc_alarm.storage import Storage  # noqa: E402


class TestSnapshot(unittest.TestCase):
    """A server folder made from a real release, then tampered with."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        # A real repository with a real remote, so "pushed" means something.
        self.repo = self.base / "repo"
        for name, data in source_snapshot.source_files(ROOT).items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.git("init", "-q", "-b", "main")
        self.commit()
        self.git("init", "-q", "--bare", str(self.base / "hub"))
        self.git("remote", "add", "origin", str(self.base / "hub"))
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin")
        self.app = self.deploy()

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=t",
             "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")

    def deploy(self) -> Path:
        package = self.base / "release.tar.gz"
        built = subprocess.run(
            ["bash", str(self.repo / "scripts/build-release.sh"), str(package)],
            capture_output=True, text=True,
        )
        self.assertEqual(built.returncode, 0, built.stderr)
        self.warning = built.stderr
        app = self.base / f"app{len(list(self.base.glob('app*')))}"
        with tarfile.open(package) as tar:
            tar.extractall(app, filter="data")
        return app

    def check(self, loaded=None):
        return source_snapshot.compare(source_snapshot.source_files(self.app), loaded)

    def test_fresh_install_matches_its_commit(self):
        check = self.check()
        self.assertTrue(check["matches_release"], check)
        self.assertEqual(check["release"]["commit"], self.git("rev-parse", "HEAD"))
        text, ok = source_snapshot.describe(check)
        self.assertTrue(ok, text)
        self.assertIn("exactly as committed", text)
        self.assertEqual(self.warning, "")

    def test_edits_on_the_server_are_named(self):
        (self.app / "usc_alarm/poller.py").write_text("# hotfix\n")
        (self.app / "usc_alarm/new.py").write_text("x = 1\n")
        (self.app / "usc_alarm/rmp.py").unlink()
        check = self.check()
        self.assertEqual(
            (check["changed"], check["extra"], check["missing"]),
            (["usc_alarm/poller.py"], ["usc_alarm/new.py"], ["usc_alarm/rmp.py"]))
        self.assertEqual(source_snapshot.describe(check)[1], False)
        self.assertIn("3 files changed", source_snapshot.describe(check)[0])

    def test_edit_after_start_is_told_apart(self):
        loaded = source_snapshot.fingerprints(source_snapshot.source_files(self.app))
        self.assertEqual(self.check(loaded)["edited_since_start"], [])
        (self.app / "run.py").write_text("# edited\n")
        self.assertEqual(self.check(loaded)["edited_since_start"], ["run.py"])

    def test_uncommitted_and_unpushed_builds_say_so(self):
        (self.repo / "run.py").write_text("# not committed\n")
        self.app = self.deploy()
        self.assertIn("uncommitted", self.warning)
        self.assertIn("uncommitted", source_snapshot.describe(self.check())[0])
        self.commit()
        self.app = self.deploy()
        self.assertIn("not on GitHub", self.warning)
        self.assertIn("before it was pushed", source_snapshot.describe(self.check())[0])

    def test_code_without_a_record_is_not_called_a_match(self):
        (self.app / source_snapshot.RELEASE_FILE).unlink()
        check = self.check()
        self.assertFalse(check["matches_release"])
        self.assertIn("not installed from a built release",
                      source_snapshot.describe(check)[0])

    def test_nothing_private_is_ever_read(self):
        for name in (
            "data/alarm.db", "data/smtp_password", ".env", "usc_alarm/.env.local",
            "usc_alarm/smtp_password", "usc_alarm/x.pem", "usc_alarm/copy.db",
            "usc_alarm/__pycache__/a.pyc", "notes.txt", ".git/config",
            "usc_alarm/report.pdf",
        ):
            path = self.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("PRIVATE")
        outside = self.base / "outside"
        outside.write_text("PRIVATE")
        (self.app / "usc_alarm/link.py").symlink_to(outside)
        files = source_snapshot.source_files(self.app)
        self.assertNotIn(b"PRIVATE", files.values())
        self.assertTrue(self.check()["matches_release"])

    def test_servers_own_degree_page_stays_there(self):
        (self.app / updater.DEGREE_PAGE).write_text("the real page")
        with patch.object(updater, "get_app_root", return_value=self.app):
            check, files = source_snapshot.snapshot()
        self.assertEqual(check["left_out"], [updater.DEGREE_PAGE.as_posix()])
        self.assertNotIn(b"the real page", files.values())
        self.assertTrue(check["matches_release"])

    def bundle(self) -> Path:
        storage = Storage(self.base / "db" / "alarm.db")
        self.addCleanup(storage.close)
        with patch.object(updater, "get_app_root", return_value=self.app):
            data = audit_log.export(storage)
        path = self.base / "audit.zip"
        path.write_bytes(data)
        return path

    def compare_with_checkout(self, *args):
        return subprocess.run(
            [sys.executable, str(self.repo / "scripts/check-server-code.py"), *args],
            capture_output=True, text=True,
        )

    def test_download_round_trip_recovers_lost_work(self):
        same = self.compare_with_checkout(str(self.bundle()))
        self.assertEqual(same.returncode, 0, same.stdout + same.stderr)
        self.assertIn("exactly what the server runs", same.stdout)

        (self.app / "usc_alarm/poller.py").write_text("# only on the server\n")
        bundle = str(self.bundle())
        differs = self.compare_with_checkout(bundle)
        self.assertEqual(differs.returncode, 1)
        self.assertIn("differs: usc_alarm/poller.py", differs.stdout)
        self.assertNotEqual((self.repo / "usc_alarm/poller.py").read_text(),
                            "# only on the server\n")
        self.compare_with_checkout("--take", bundle)
        self.assertEqual((self.repo / "usc_alarm/poller.py").read_text(),
                         "# only on the server\n")
        self.assertEqual(self.git("status", "--porcelain"), "M usc_alarm/poller.py")

    def test_take_cannot_write_outside_the_project(self):
        path = self.base / "bad.zip"
        with zipfile.ZipFile(path, "w") as out:
            out.writestr("code-check.json", json.dumps({
                "version": "1", "release": None, "left_out": []}))
            out.writestr("code/usc_alarm/../../evil.py", "x")
            out.writestr("code/.env", "x")
        result = self.compare_with_checkout("--take", str(path))
        self.assertEqual(result.stdout.count("refused"), 2)
        self.assertFalse((self.base / "evil.py").exists())
        self.assertFalse((self.repo / ".env").exists())

    def test_measurements_survive_a_failed_copy(self):
        storage = Storage(self.base / "db" / "alarm.db")
        self.addCleanup(storage.close)
        with patch.object(source_snapshot, "snapshot", side_effect=OSError("x")):
            data = audit_log.export(storage)
        with zipfile.ZipFile(io.BytesIO(data)) as out:
            self.assertEqual(out.namelist(), ["audit.json"])


if __name__ == "__main__":
    unittest.main()
