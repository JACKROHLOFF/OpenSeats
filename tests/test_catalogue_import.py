"""Focused tests for the offline saved-catalogue HTML importer."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm.catalogue import CatalogueClient, CatalogueError


PROJECT_ROOT = Path(__file__).resolve().parent.parent
IMPORT_SCRIPT = PROJECT_ROOT / "scripts" / "import_catalogue_html.py"

MIXED_INDEX_HTML = """
<a href="preview_program.php?catoid=21&amp;poid=1001">Economics (BA)</a>
<a href="https://catalogue.usc.edu/preview_program.php?catoid=21&poid=1002">
  Business Finance Minor
</a>
<a href="preview_program.php?catoid=22&amp;poid=2001">Economics (BA)</a>
"""


class TestCatalogueHTMLPersistence(unittest.TestCase):
    def test_saves_only_requested_catalogue_and_updates_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            data_dir = Path(tempdir) / "data"
            client = CatalogueClient(data_dir=data_dir)

            payload = client.save_program_index_from_html(
                MIXED_INDEX_HTML,
                catoid=21,
                label="2025-2026",
            )

            destination = data_dir / "catalogue_program_index_21.json"
            persisted = json.loads(destination.read_text(encoding="utf-8"))
            self.assertEqual(payload, persisted)
            self.assertEqual(payload["count"], 2)
            self.assertEqual({p["catoid"] for p in payload["programs"]}, {21})
            self.assertEqual(client.load_program_index(21), payload)
            self.assertEqual(list(data_dir.glob(".*.tmp")), [])

    def test_rejects_missing_data_directory_and_wrong_catalogue(self) -> None:
        with self.assertRaisesRegex(CatalogueError, "data directory"):
            CatalogueClient().save_program_index_from_html(
                MIXED_INDEX_HTML,
                catoid=21,
                label="2025-2026",
            )

        with tempfile.TemporaryDirectory() as tempdir:
            client = CatalogueClient(data_dir=tempdir)
            with self.assertRaisesRegex(CatalogueError, "catalogue ID 20"):
                client.save_program_index_from_html(
                    MIXED_INDEX_HTML,
                    catoid=20,
                    label="2024-2025",
                )

    def test_failed_atomic_replace_preserves_existing_index(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            data_dir = Path(tempdir)
            destination = data_dir / "catalogue_program_index_21.json"
            destination.write_text('{"known": "good"}\n', encoding="utf-8")
            client = CatalogueClient(data_dir=data_dir)

            with patch(
                "usc_alarm.catalogue.os.replace",
                side_effect=OSError("simulated replace failure"),
            ):
                with self.assertRaisesRegex(CatalogueError, "Could not save"):
                    client.save_program_index_from_html(
                        MIXED_INDEX_HTML,
                        catoid=21,
                        label="2025-2026",
                    )

            self.assertEqual(
                destination.read_text(encoding="utf-8"),
                '{"known": "good"}\n',
            )
            self.assertEqual(list(data_dir.glob(".*.tmp")), [])


class TestCatalogueHTMLCLI(unittest.TestCase):
    def test_cli_imports_local_html_without_network_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            html_path = root / "saved-programs.html"
            output_dir = root / "data"
            html_path.write_text(MIXED_INDEX_HTML, encoding="utf-8")

            result = subprocess.run(
                [
                    sys.executable,
                    str(IMPORT_SCRIPT),
                    str(html_path),
                    "--catoid",
                    "21",
                    "--label",
                    "2025-2026",
                    "--output-dir",
                    str(output_dir),
                ],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Imported 2 programs", result.stdout)
            payload = json.loads(
                (output_dir / "catalogue_program_index_21.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["label"], "2025-2026")
            self.assertEqual(payload["count"], 2)

    def test_cli_reports_catoid_mismatch_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            html_path = root / "saved-programs.html"
            html_path.write_text(MIXED_INDEX_HTML, encoding="utf-8")

            result = subprocess.run(
                [
                    sys.executable,
                    str(IMPORT_SCRIPT),
                    str(html_path),
                    "--catoid",
                    "20",
                    "--label",
                    "2024-2025",
                    "--output-dir",
                    str(root / "data"),
                ],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 1)
            self.assertIn("No program links for catalogue ID 20", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse((root / "data").exists())


if __name__ == "__main__":
    unittest.main()
