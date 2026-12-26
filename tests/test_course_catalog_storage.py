"""Persistence and operator tests for the offline course catalogue."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from scripts import import_course_catalogue as catalogue_import
from usc_alarm.planner.prerequisites import parse_saved_course_html
from usc_alarm import storage as storage_module
from usc_alarm.storage import Storage


def source_url(catoid: int, coid: int) -> str:
    return (
        "https://catalogue.usc.edu/preview_course_nopop.php?"
        f"catoid={catoid}&coid={coid}"
    )


def course_page(
    course_code: str,
    prerequisite: str | None,
    *,
    title: str = "Course title",
    terms_offered: str | None = "FaSp",
    catoid: int = 21,
    coid: int = 100,
) -> str:
    field = (
        ""
        if prerequisite is None
        else f"<p><strong>Prerequisites:</strong> {prerequisite}</p>"
    )
    terms = (
        ""
        if terms_offered is None
        else f"<p>Terms Offered: {terms_offered}</p>"
    )
    return (
        "<!doctype html><html><body>"
        '<a href="javascript:void(0)" onclick="acalogPopup('
        f"'/preview_course.php?catoid={catoid}&amp;coid={coid}"
        '&amp;print\', \'print_preview\')">Print</a>'
        f"<h1>{course_code} - {title}</h1>"
        "<p>Units: 4</p>"
        f"{terms}"
        f"{field}</body></html>"
    )


def parsed_record(
    *,
    catoid: int = 21,
    coid: int = 100,
    course_code: str = "ECON 352",
    prerequisite: str | None = "ECON 203 and ECON 205.",
) -> tuple[dict[str, object], str, str]:
    html = course_page(
        course_code, prerequisite, catoid=catoid, coid=coid
    )
    url = source_url(catoid, coid)
    record = parse_saved_course_html(
        html,
        catoid=catoid,
        catalogue_label="2025-2026",
        source_url=url,
        verified_at="2026-07-16",
    )
    return record, url, hashlib.sha256(html.encode()).hexdigest()


class CourseCatalogStorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "catalog.db"
        self.storage = Storage(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def save(
        self,
        *,
        catoid: int = 21,
        coid: int = 100,
        course_code: str = "ECON 352",
        prerequisite: str | None = "ECON 203 and ECON 205.",
    ) -> dict[str, object]:
        record, url, source_hash = parsed_record(
            catoid=catoid,
            coid=coid,
            course_code=course_code,
            prerequisite=prerequisite,
        )
        self.storage.save_course_catalog_record(
            catoid,
            "2025-2026",
            record,
            url,
            source_hash,
            "2026-07-16",
        )
        return record

    def test_migration_and_verified_roundtrip(self) -> None:
        with self.storage._connect() as conn:
            conn.execute("DROP TABLE course_catalog")
            conn.execute("PRAGMA user_version = 10")
        self.storage = Storage(self.db_path)

        self.save()
        records = self.storage.get_course_catalog_records(21)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["course_code"], "ECON 352")
        self.assertEqual(records[0]["prerequisites"], ["ECON 203", "ECON 205"])
        self.assertEqual(records[0]["terms_offered"], "Fall,Spring")
        self.assertTrue(records[0]["verified"])
        self.assertFalse(records[0]["needs_review"])
        self.assertIn("USC Catalogue 2025-2026", records[0]["source"])
        with self.storage._connect() as conn:
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(course_catalog)")
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            index = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'index' AND name = 'idx_course_catalog_catoid'
                """
            ).fetchone()
        self.assertIn("terms_offered", columns)
        self.assertEqual(version, storage_module.SCHEMA_VERSION)
        self.assertIsNotNone(index)

        dataset = self.storage.course_catalog_dataset_version(21)
        self.assertEqual(dataset["catoid"], 21)
        self.assertEqual(dataset["count"], 1)
        self.assertRegex(dataset["source_hash"], r"^[0-9a-f]{64}$")

    def test_records_are_user_independent_and_survive_user_deletion(self) -> None:
        first = self.storage.create_user("first", "password123")
        self.storage.create_user("second", "password123")
        self.save()
        self.assertTrue(self.storage.delete_user(first.id))

        records = self.storage.get_course_catalog_records(21)
        self.assertEqual(
            [record["course_code"] for record in records], ["ECON 352"]
        )
        with self.storage._connect() as conn:
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(course_catalog)")
            }
        self.assertNotIn("user_id", columns)

    def test_catoid_and_optional_code_filters_are_exact(self) -> None:
        self.save(catoid=21, coid=100, course_code="ECON 352")
        self.save(
            catoid=21,
            coid=101,
            course_code="ECON 353",
            prerequisite="ECON 352",
        )
        self.save(
            catoid=22,
            coid=200,
            course_code="ECON 352",
            prerequisite="No prerequisites.",
        )

        self.assertEqual(
            [row["course_code"] for row in self.storage.get_course_catalog_records(21)],
            ["ECON 352", "ECON 353"],
        )
        filtered = self.storage.get_course_catalog_records(21, ["econ-353"])
        self.assertEqual([row["course_code"] for row in filtered], ["ECON 353"])
        other = self.storage.get_course_catalog_records(22)
        self.assertEqual(len(other), 1)
        self.assertEqual(other[0]["prerequisites"], [])
        self.assertIsNone(self.storage.course_catalog_dataset_version(23))

    def test_extra_html_is_never_stored(self) -> None:
        record, url, source_hash = parsed_record()
        marker = "<html data-private='never-store-this'>"
        record["html"] = marker
        record["unparsed_page"] = marker
        self.storage.save_course_catalog_record(
            21, "2025-2026", record, url, source_hash, "2026-07-16"
        )
        with self.storage._connect() as conn:
            row = conn.execute("SELECT * FROM course_catalog").fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn(marker, "\n".join(str(value) for value in tuple(row)))
        self.assertNotIn("html", {str(key) for key in row.keys()})

    def test_unverified_record_stays_conservative(self) -> None:
        record, url, source_hash = parsed_record(
            prerequisite="ECON 203 or ECON 205"
        )
        # Even if an external caller attaches a guessed dependency, storage
        # must not pass it to the solver while the parser says unverified.
        record["prerequisites"] = ["ECON 203"]
        self.storage.save_course_catalog_record(
            21, "2025-2026", record, url, source_hash, "2026-07-16"
        )
        saved = self.storage.get_course_catalog_records(21)[0]
        self.assertFalse(saved["verified"])
        self.assertTrue(saved["needs_review"])
        self.assertEqual(saved["prerequisites"], [])
        self.assertEqual(saved["raw_prerequisite_text"], "ECON 203 or ECON 205")
        self.assertIn("Alternative", saved["issue"])

    def test_validation_rejects_unbounded_or_invalid_records(self) -> None:
        record, url, source_hash = parsed_record()
        cases = (
            (0, "2025-2026", record, url, source_hash),
            (21, "", record, url, source_hash),
            (
                21,
                "2025-2026",
                {**record, "course_code": "not a course"},
                url,
                source_hash,
            ),
            (21, "2025-2026", record, url, "not-a-hash"),
            (21, "2025-2026", {**record, "units": 100}, url, source_hash),
        )
        for values in cases:
            with self.subTest(values=values[:2]), self.assertRaises(ValueError):
                self.storage.save_course_catalog_record(*values, "2026-07-16")


class CourseCatalogImportCLITest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "cli.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_main(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = catalogue_import.main(argv)
        return status, stdout.getvalue(), stderr.getvalue()

    def test_single_file_unverified_import_is_successful(self) -> None:
        path = self.root / "econ352.html"
        path.write_text(course_page("ECON 352", "ECON 203 or ECON 205"))
        status, stdout, stderr = self.run_main(
            [
                str(path),
                "--catoid",
                "21",
                "--label",
                "2025-2026",
                "--source-url",
                source_url(21, 100),
                "--verified-at",
                "2026-07-16",
                "--db",
                str(self.db_path),
            ]
        )
        self.assertEqual(status, 0, stderr)
        self.assertIn("1 imported", stdout)
        self.assertIn("1 need review", stdout)
        saved = Storage(self.db_path).get_course_catalog_records(21)[0]
        self.assertFalse(saved["verified"])

    def test_multiple_files_use_manifest_and_hash_exact_source_bytes(self) -> None:
        first = self.root / "econ352.html"
        second = self.root / "econ353.html"
        first_html = course_page("ECON 352", "ECON 203")
        second_html = course_page("ECON 353", "ECON 352", coid=101)
        first.write_text(first_html)
        second.write_text(second_html)
        manifest = self.root / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    first.name: source_url(21, 100),
                    second.name: source_url(21, 101),
                }
            )
        )

        status, stdout, stderr = self.run_main(
            [
                str(first),
                str(second),
                "--catoid",
                "21",
                "--label",
                "2025-2026",
                "--manifest",
                str(manifest),
                "--db",
                str(self.db_path),
            ]
        )
        self.assertEqual(status, 0, stderr)
        self.assertIn("2 imported", stdout)
        rows = Storage(self.db_path).get_course_catalog_records(21)
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0]["source_hash"], hashlib.sha256(first.read_bytes()).hexdigest()
        )

    def test_input_errors_fail_before_database_creation(self) -> None:
        path = self.root / "course.html"
        path.write_text(course_page("ECON 352", "ECON 203"))
        cases = (
            [str(path), "--catoid", "21", "--label", "2025-2026"],
            [
                str(path),
                "--catoid",
                "21",
                "--label",
                "2025-2026",
                "--source-url",
                source_url(22, 100),
            ],
        )
        for argv in cases:
            with self.subTest(argv=argv):
                status, _, stderr = self.run_main([*argv, "--db", str(self.db_path)])
                self.assertEqual(status, 1)
                self.assertIn("Import failed", stderr)
                self.assertFalse(self.db_path.exists())

        unidentified = self.root / "unidentified.html"
        unidentified.write_text(
            '<html><body><a href="/preview_course.php?catoid=21&amp;'
            'coid=101&amp;print">Print</a>No course heading</body></html>'
        )
        status, _, stderr = self.run_main(
            [
                str(unidentified),
                "--catoid",
                "21",
                "--label",
                "2025-2026",
                "--source-url",
                source_url(21, 101),
                "--db",
                str(self.db_path),
            ]
        )
        self.assertEqual(status, 1)
        self.assertIn("No single identifiable course heading", stderr)
        self.assertFalse(self.db_path.exists())

    def test_saved_course_page_must_match_source_identity(self) -> None:
        path = self.root / "course.html"
        variants = (
            course_page("ECON 352", "ECON 203", coid=999),
            course_page("ECON 352", "ECON 203").replace(
                "'/preview_course.php",
                "'https://evil.example/preview_course.php",
            ),
        )
        for html in variants:
            with self.subTest(html=html[:100]):
                path.write_text(html)
                status, _, stderr = self.run_main(
                    [
                        str(path),
                        "--catoid",
                        "21",
                        "--label",
                        "2025-2026",
                        "--source-url",
                        source_url(21, 100),
                        "--db",
                        str(self.db_path),
                    ]
                )
                self.assertEqual(status, 1)
                self.assertIn("does not match", stderr)
                self.assertFalse(self.db_path.exists())

    def test_source_url_must_be_canonical(self) -> None:
        canonical = source_url(21, 100)
        invalid = (
            canonical.replace("https://", "http://"),
            canonical.replace(
                "catalogue.usc.edu", "user@catalogue.usc.edu"
            ),
            canonical.replace("catalogue.usc.edu", "catalogue.usc.edu:444"),
            canonical + "#saved",
            canonical + "&extra=1",
            canonical.replace("coid=100", "coid=100&coid=101"),
        )
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(
                catalogue_import.ImportInputError
            ):
                catalogue_import.validate_source_url(url, 21)


if __name__ == "__main__":
    unittest.main()
