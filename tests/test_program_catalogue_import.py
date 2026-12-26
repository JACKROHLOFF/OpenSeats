"""Focused tests for the saved USC program-page importer."""

from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from scripts import import_program_catalogue as program_import
from usc_alarm.storage import Storage


PROGRAM_HTML = """
<!doctype html>
<html><body>
<a href="javascript:void(0)" onclick="acalogPopup('/preview_program.php?catoid=22&amp;poid=12345&amp;print', 'print_preview')">Print</a>
<h1>Economics (BA)</h1>
<h2>Lower-division requirements</h2>
<ul>
  <li><a href="preview_course.php?catoid=22&amp;coid=100">
    ECON 203 - Principles of Microeconomics
  </a> Units: 4</li>
</ul>
<h2>Upper-division requirements</h2>
<ul>
  <li><a href="preview_course.php?catoid=22&amp;coid=101">
    ECON 351 - Microeconomics for Business
  </a> Units: 4</li>
</ul>
<p>Total: 48 units</p>
</body></html>
"""


def source_url(catoid: int = 22, poid: int = 12345) -> str:
    return (
        "https://catalogue.usc.edu/preview_program.php?"
        f"catoid={catoid}&poid={poid}"
    )


class ProgramCatalogueImportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.html_path = self.root / "program.html"
        self.html_path.write_text(PROGRAM_HTML, encoding="utf-8")
        self.db_path = self.root / "programs.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_main(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = program_import.main(argv)
        return status, stdout.getvalue(), stderr.getvalue()

    def args(self, *, url: str | None = None) -> list[str]:
        return [
            str(self.html_path),
            "--catoid",
            "22",
            "--poid",
            "12345",
            "--source-url",
            url or source_url(),
            "--db",
            str(self.db_path),
        ]

    def test_imports_compact_parsed_program_with_exact_provenance(self) -> None:
        status, stdout, stderr = self.run_main(self.args())

        self.assertEqual(status, 0, stderr)
        self.assertIn("Imported Economics (BA)", stdout)
        saved = Storage(self.db_path).get_cached_program(22, 12345)
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved["title"], "Economics (BA)")
        self.assertEqual(saved["data"]["source_url"], source_url())
        self.assertEqual(
            saved["data"]["source_sha256"],
            hashlib.sha256(self.html_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(saved["data"]["course_codes"], ["ECON 203", "ECON 351"])
        self.assertEqual(len(saved["data"]["requirements"]), 2)
        with Storage(self.db_path)._connect() as conn:
            raw = str(conn.execute("SELECT data_json FROM catalogue_programs").fetchone()[0])
        self.assertNotIn("<!doctype html>", raw.lower())

    def test_rejects_mismatched_or_noncanonical_source_before_db_creation(self) -> None:
        invalid_urls = (
            source_url(catoid=21),
            source_url(poid=999),
            source_url().replace("https://", "http://"),
            source_url().replace("catalogue.usc.edu", "catalogue.usc.edu.example"),
            source_url() + "&returnto=9396",
        )
        for url in invalid_urls:
            with self.subTest(url=url):
                status, _, stderr = self.run_main(self.args(url=url))
                self.assertEqual(status, 1)
                self.assertIn("official HTTPS USC catalogue", stderr)
                self.assertFalse(self.db_path.exists())

    def test_rejects_unidentifiable_page_before_db_creation(self) -> None:
        self.html_path.write_text(
            '<html><body><a href="/preview_program.php?catoid=22&amp;'
            'poid=12345&amp;print">Print</a><p>Unrelated saved page</p>'
            "</body></html>",
            encoding="utf-8",
        )

        status, _, stderr = self.run_main(self.args())

        self.assertEqual(status, 1)
        self.assertIn("no identifiable program title", stderr)
        self.assertFalse(self.db_path.exists())

    def test_rejects_saved_page_with_different_program_identity(self) -> None:
        variants = (
            PROGRAM_HTML.replace("poid=12345", "poid=99999"),
            PROGRAM_HTML.replace(
                "'/preview_program.php",
                "'https://evil.example/preview_program.php",
            ),
        )
        for html in variants:
            with self.subTest(html=html[:100]):
                self.html_path.write_text(html, encoding="utf-8")
                status, _, stderr = self.run_main(self.args())
                self.assertEqual(status, 1)
                self.assertIn("does not match", stderr)
                self.assertFalse(self.db_path.exists())

    def test_conflicting_ids_and_oversized_files_fail_preflight(self) -> None:
        with self.assertRaises(program_import.ImportInputError):
            program_import.prepare_program_import(
                self.html_path,
                catoid=22,
                poid=12345,
                source_url=source_url(poid=54321),
            )

        with self.html_path.open("wb") as output:
            output.truncate(program_import.MAX_HTML_BYTES + 1)
        status, _, stderr = self.run_main(self.args())
        self.assertEqual(status, 1)
        self.assertIn("import limit", stderr)
        self.assertFalse(self.db_path.exists())


if __name__ == "__main__":
    unittest.main()
