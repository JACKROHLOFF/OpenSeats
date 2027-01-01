"""Tests for the allowlist-based release archive builder."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm import updater


PROJECT_ROOT = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = PROJECT_ROOT / "scripts" / "build-release.sh"


class TestReleaseBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "project"
        self.root.mkdir()
        (self.root / "scripts").mkdir()
        shutil.copy2(BUILD_SCRIPT, self.root / "scripts" / "build-release.sh")
        os.chmod(self.root / "scripts" / "build-release.sh", 0o755)

        self._write("run.py", "print('release')\n")
        self._write("requirements.txt", "flask>=3.0\n")
        self._write("reset_root_password.py", "# safe recovery tool\n")
        self._write("README.md", "# Test release\n")
        self._write("STYLE.md", "# Test style\n")
        self._write(".gitignore", "data/\n")
        self._write("usc_alarm/__init__.py", '__version__ = "test"\n')
        shutil.copy2(
            PROJECT_ROOT / "usc_alarm" / "updater.py",
            self.root / "usc_alarm" / "updater.py",
        )
        self._write("usc_alarm/web.py", "# required app module\n")
        self._write("usc_alarm/data/catalogue.json", "{}\n")
        self._write("usc_alarm/planner/prerequisites.py", "# offline parser\n")
        self._write("usc_alarm/planner/sections.py", "# section ranker\n")
        self._write("usc_alarm/planner/conflicts.py", "# conflict checks\n")
        self._write(
            "usc_alarm/templates/plan_sections.html",
            "<!-- published sections -->\n",
        )
        self._write("deploy/env.example", "FLASK_SECRET_KEY=replace-me\n")
        self._write("tests/test_smoke.py", "# safe test\n")
        self._write("scripts/helper.sh", "#!/bin/sh\n")
        self._write("scripts/import_course_catalogue.py", "# offline importer\n")

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _write(self, relative: str, content: str = "private\n") -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _build(self, output: Path | None = None) -> subprocess.CompletedProcess[str]:
        command = [str(self.root / "scripts" / "build-release.sh")]
        if output is not None:
            command.append(str(output))
        return subprocess.run(
            command,
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    @staticmethod
    def _member_names(archive: Path) -> set[str]:
        with tarfile.open(archive, "r:gz") as package:
            return {
                member.name.removeprefix("./").rstrip("/")
                for member in package.getmembers()
                if member.name.removeprefix("./").rstrip("/")
            }

    def _manual_archive(
        self, member_name: str, content: bytes = b"private\n"
    ) -> Path:
        archive = Path(self.tempdir.name) / "manual-upload.tar.gz"
        required = (
            "run.py",
            "requirements.txt",
            "usc_alarm/__init__.py",
            "usc_alarm/updater.py",
            "usc_alarm/web.py",
        )
        with tarfile.open(archive, "w:gz") as package:
            for relative in required:
                package.add(self.root / relative, arcname=relative)
            info = tarfile.TarInfo(member_name)
            info.size = len(content)
            package.addfile(info, io.BytesIO(content))
        return archive

    def test_default_build_contains_only_allowlisted_release_files(self) -> None:
        # None of these unapproved top-level paths may enter the package.
        self._write("data/alarm.db")
        self._write("data/alarm.db-wal")
        self._write(".venv/bin/python")
        self._write("USC STARS Report PRIVATE.pdf")
        self._write("data/imports/private-course.html")
        self._write("notes.txt")

        result = self._build()
        archive = self.root / "usc-alarm.tar.gz"
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(archive.is_file())

        names = self._member_names(archive)
        expected = {
            ".gitignore",
            "README.md",
            "STYLE.md",
            "requirements.txt",
            "reset_root_password.py",
            "run.py",
            "deploy/env.example",
            "scripts/build-release.sh",
            "scripts/helper.sh",
            "scripts/import_course_catalogue.py",
            "tests/test_smoke.py",
            "usc_alarm/RELEASE.json",
            "usc_alarm/__init__.py",
            "usc_alarm/web.py",
            "usc_alarm/data/catalogue.json",
            "usc_alarm/planner/conflicts.py",
            "usc_alarm/planner/prerequisites.py",
            "usc_alarm/planner/sections.py",
            "usc_alarm/templates/plan_sections.html",
        }
        self.assertTrue(expected.issubset(names), expected - names)
        self.assertFalse(
            {
                "data/alarm.db",
                "data/imports/private-course.html",
                ".venv/bin/python",
                "notes.txt",
            }
            & names
        )
        self.assertFalse(any(name.lower().endswith(".pdf") for name in names))
        self.assertTrue(
            {name.split("/", 1)[0] for name in names}
            <= updater.ALLOWED_TOP_LEVEL
        )

        # The generated package also satisfies the installer's independent
        # member and required-file validation.
        info = updater.validate_archive(archive)
        self.assertEqual(info.version_hint, "test")
        self.assertIn("scripts", info.top_level)

    def test_forbidden_patterns_are_excluded_inside_allowed_directories(self) -> None:
        forbidden = {
            "usc_alarm/cache.db",
            "usc_alarm/cache.db-wal",
            "usc_alarm/cache.db-shm",
            "usc_alarm/cache.DB-journal",
            "usc_alarm/cache.sqlite-journal",
            "usc_alarm/cache.sqlite3-journal",
            "usc_alarm/private.PdF",
            "usc_alarm/__pycache__/module.pyc",
            "usc_alarm/.git/config",
            "usc_alarm/.venv/bin/activate",
            "usc_alarm/secret_key",
            "usc_alarm/credentials-prod.json",
            "usc_alarm/smtp_password",
            "deploy/.env",
            "deploy/server.pem",
            "tests/fixture.zip",
            "tests/fixture.ZIP",
            "tests/bundle.tar.gz",
            "tests/bundle.tar.zst",
            "tests/bundle.lz4",
            "tests/.DS_Store",
            "tests/._resource",
            "tests/__MACOSX/metadata",
        }
        for path in forbidden:
            self._write(path)

        archive = Path(self.tempdir.name) / "release-output.tar.gz"
        result = self._build(archive)
        self.assertEqual(result.returncode, 0, result.stderr)
        names = self._member_names(archive)
        self.assertFalse(forbidden & names, forbidden & names)

        for name in names:
            lower = name.lower()
            parts = lower.split("/")
            self.assertFalse(
                {".git", ".venv", "venv", "__pycache__", "__macosx"}
                & set(parts),
                name,
            )
            self.assertFalse(parts[-1] == ".ds_store", name)
            self.assertFalse(parts[-1].startswith("._"), name)
            self.assertFalse(
                lower.endswith((
                    ".pyc", ".pyo", ".pyd", ".pdf", ".db", ".db-wal",
                    ".db-shm", ".db-journal", ".sqlite", ".sqlite3",
                    ".sqlite-journal", ".sqlite3-journal", ".tar", ".tar.gz",
                    ".tgz", ".zip", ".gz", ".bz2", ".xz", ".7z",
                    ".rar", ".whl", ".zst", ".lz4", ".pem", ".key",
                    ".p12", ".pfx",
                )),
                name,
            )

    def test_updater_rejects_private_content_nested_in_allowed_paths(self) -> None:
        forbidden = {
            "usc_alarm/private.pdf",
            "usc_alarm/cache.db",
            "usc_alarm/cache.sqlite-wal",
            "usc_alarm/cache.sqlite-journal",
            "usc_alarm/cache.sqlite3-journal",
            "tests/fixture.zip",
            "tests/bundle.tar.gz",
            "tests/bundle.tar.zst",
            "tests/bundle.lz4",
            "deploy/.env.production",
            "usc_alarm/secret_key",
            "usc_alarm/api_key.txt",
            "usc_alarm/access_token.json",
            "usc_alarm/client_secret.json",
            "usc_alarm/flask_secret_key",
            "usc_alarm/secrets/value.txt",
            "usc_alarm/credentials-prod.json",
            "usc_alarm/service-account-prod.json",
            "usc_alarm/server.pem",
            "usc_alarm/id_ed25519",
            "usc_alarm/vendor/.git/config",
            "usc_alarm/__pycache__/module.py",
        }
        for member_name in forbidden:
            with self.subTest(member_name=member_name):
                archive = self._manual_archive(member_name)
                with self.assertRaises(ValueError) as caught:
                    updater.validate_archive(archive)
                self.assertIn("Package contains", str(caught.exception))

    def test_updater_allows_versioned_catalogue_json(self) -> None:
        member_name = "usc_alarm/data/catalogue_program_index_22.json"
        archive = self._manual_archive(member_name, b'{"programs": []}\n')

        info = updater.validate_archive(archive)

        self.assertEqual(info.version_hint, "test")
        self.assertEqual(info.member_count, 6)
        with tempfile.TemporaryDirectory() as td:
            staged = updater.stage_archive(archive, Path(td))
            self.assertTrue(staged.staged)
            self.assertTrue(
                (updater.staging_path(Path(td)) / member_name).is_file()
            )

    def test_updater_ignores_case_variant_finder_metadata(self) -> None:
        member_name = "tests/.ds_store"
        archive = self._manual_archive(member_name)

        info = updater.validate_archive(archive)

        self.assertEqual(info.member_count, 5)
        with tempfile.TemporaryDirectory() as td:
            updater.stage_archive(archive, Path(td))
            self.assertFalse(
                (updater.staging_path(Path(td)) / member_name).exists()
            )

    def test_builder_fails_closed_on_secret_alias(self) -> None:
        self._write("usc_alarm/client_secret.json")
        archive = Path(self.tempdir.name) / "secret-release.tar.gz"

        result = self._build(archive)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("secret material", result.stderr)
        self.assertFalse(archive.exists())

    def test_updater_rejects_duplicate_normalized_paths(self) -> None:
        archive = Path(self.tempdir.name) / "duplicate-upload.tar.gz"
        required = (
            "run.py",
            "requirements.txt",
            "usc_alarm/__init__.py",
            "usc_alarm/web.py",
        )
        with tarfile.open(archive, "w:gz") as package:
            for relative in required:
                package.add(self.root / relative, arcname=relative)
            content = b"print('shadowed')\n"
            info = tarfile.TarInfo("./run.py")
            info.size = len(content)
            package.addfile(info, io.BytesIO(content))

        with self.assertRaisesRegex(ValueError, "duplicate normalized path"):
            updater.validate_archive(archive)

    def test_failed_build_does_not_replace_existing_release(self) -> None:
        output = Path(self.tempdir.name) / "usc-alarm.tar.gz"
        output.write_bytes(b"known-good-release")
        (self.root / "usc_alarm" / "web.py").unlink()

        result = self._build(output)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing required file usc_alarm/web.py", result.stderr)
        self.assertEqual(output.read_bytes(), b"known-good-release")

    def test_link_entries_fail_closed(self) -> None:
        link = self.root / "usc_alarm" / "linked.py"
        try:
            link.symlink_to("web.py")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable on this platform")
        output = Path(self.tempdir.name) / "usc-alarm.tar.gz"

        result = self._build(output)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("link entry", result.stderr)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
