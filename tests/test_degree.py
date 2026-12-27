"""Tests for the Degree Status Planner: STARS parsing, catalogue client,
cross-checking, storage, and the degree routes."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm import catalogue as cat
from usc_alarm import degree_compare as dc
from usc_alarm import stars_parser as sp
from usc_alarm.catalogue import CatalogueClient
from usc_alarm import storage as storage_module
from usc_alarm.storage import Storage
from usc_alarm.web import create_app

DIV = "_" * 40

# A synthetic, privacy-safe STARS report shaped like pypdf's flattened output.
STARS_TEXT = "\n".join([
    "STARS Report for JANE T DOE ID# 1234567",
    DIV,
    "PERTINENT DATA SECTION",
    "PROGRAM: 12345 ECONOMICS AT LEAST",
    "BACHELOR OF ARTS",
    "CATALOG YEAR: 20263",
    "Current Class Level Junior",
    "Term of USC Entrance 20233",
    "MINOR: Mathematics 20263",
    "PREPARED: 07/15/2026 - 10:30:00",
    "A MINIMUM OF 128 UNITS IS REQUIRED FOR DEGREE",
    DIV,
    "NO REQUIRED FOR DEGREE COMPLETION EARNED: 72.0 UNITS "
    "IN-PROCESS: 19.0 UNITS --> NEEDS: 37.0 UNITS",
    DIV,
    "AT LEAST ONE REQUIREMENT HAS NOT BEEN SATISFIED",
    DIV,
    "NO MAJOR REQUIREMENTS FOR B.A. ECONOMICS: EARNED: 24.0 UNITS "
    "--> NEEDS: 12.0 UNITS "
    "+ 1) LOWER DIVISION REQUIREMENTS 1 COURSE TAKEN NEEDS: 0 "
    "SELECT FROM: ECON 203 ECON 205 "
    "20241 ECON 203 4.0 A PRINCIPLES OF MICROECONOMICS "
    "- 2) UPPER DIVISION ELECTIVES --> NEEDS: 8.0 UNITS "
    "SELECT FROM: ECON 3** ECON 4**",
    DIV,
    "OK GENERAL EDUCATION REQUIREMENT EARNED: 24.0 UNITS "
    "+ 1) CATEGORY A: THE ARTS 1 COURSE TAKEN 20241 ARLT 100 4.0 A THE ARTS",
    DIV,
    "IP FOREIGN LANGUAGE REQUIREMENT --> NEEDS: SEE BELOW "
    "20253 SPAN 220 4.0 RG SPANISH IV",
])

HOMEPAGE_HTML = """
<select id="catalog" name="catalog">
<option value="33" selected>Entire Catalogue</option>
<option value="22" selected>USC Catalogue 2026-2027</option>
<option value="21" >USC Catalogue 2025-2026 [ARCHIVED CATALOGUE]</option>
<option value="20" >USC Catalogue 2024-2025 [ARCHIVED CATALOGUE]</option>
</select>
"""

PROGRAM_HTML = """
<h1 id="acalog-page-title">Economics (BA)</h1>
<div class="block_content">
<p>The Bachelor of Arts in Economics requires the following.</p>
<h2>Lower-Division Requirements (16 units)</h2>
<ul class="acalog-core">
<li class="acalog-course"><a href="preview_course_nopop.php?catoid=22&coid=1">ECON 203g - Principles of Microeconomics</a> Units: 4</li>
<li class="acalog-course"><a href="preview_course_nopop.php?catoid=22&coid=2">ECON 205g - Principles of Macroeconomics</a> Units: 4</li>
</ul>
<h2>Upper-Division Requirements (24 units)</h2>
<h3>Complete the following:</h3>
<ul class="acalog-core">
<li class="acalog-course"><a href="preview_course_nopop.php?catoid=22&coid=3">ECON 303 - Intermediate Microeconomic Theory</a> Units: 4</li>
</ul>
<p>At least 12 of the upper-division units must be at the 400 level.</p>
<h2>Total: 48 units required for the major</h2>
</div>
"""

AJAX_PROGRAM_HTML = """
<a href="#" onclick="hideCatalogData('22', '1', '31777', '', this, 'a:0:{}'); return false;"></a>
<div class="td_dark">
<h2>Political Economy (BA)</h2>
<h3>Lower-Division Courses (16 Units)</h3>
<ul><li><span><a href="#" aria-label="View course details for ECON 203g Principles of Microeconomics    " onClick="showCourse('22', '358945',this); return false;">ECON 203g Principles of Microeconomics</a> Units: 4</span></li>
<li><span><a href="#" aria-label="View course details for ECON 303 Intermediate Microeconomic Theory    " onClick="showCourse('22', '358999',this); return false;">ECON 303 Intermediate Microeconomic Theory</a> Units: 4</span></li></ul>
<h2>Total: 48 units required for the major</h2>
</div>
"""

PROGRAM_INDEX_HTML = """
<ul>
<li><a href="https://catalogue.usc.edu/preview_program.php?catoid=22&amp;poid=31777&amp;returnto=9396">Political Economy (BA)</a></li>
<li><a href="preview_program.php?catoid=22&poid=31599&returnto=9396">Business Finance Minor</a></li>
<li><a href="preview_program.php?catoid=22&poid=31591&returnto=9396">Business Administration (BS)</a></li>
<li><a href="preview_program.php?catoid=22&poid=31653&returnto=9396">Accounting (BS)</a></li>
</ul>
"""


class TestStarsParser(unittest.TestCase):
    def setUp(self):
        self.data = sp.parse_stars(STARS_TEXT)

    def test_header(self):
        h = self.data["header"]
        self.assertEqual(h["major"], "ECONOMICS")
        self.assertEqual(h["minor"], "Mathematics")
        self.assertEqual(h["degree"], "BACHELOR OF ARTS")
        self.assertEqual(h["catalog_year_label"], "2026-2027")
        self.assertEqual(h["class_level"], "Junior")

    def test_units(self):
        self.assertEqual(self.data["units"], {
            "required": 128.0, "earned": 72.0,
            "in_process": 19.0, "needs": 37.0,
        })

    def test_overall_status(self):
        self.assertIn("not been satisfied", self.data["overall_status"])

    def test_sections_and_statuses(self):
        kinds = {(s["kind"], s["status"]) for s in self.data["sections"]}
        self.assertIn(("major", "NO"), kinds)
        self.assertIn(("ge", "OK"), kinds)
        self.assertIn(("language", "IP"), kinds)

    def test_format_stars_title_sentence_cases_all_caps(self):
        self.assertEqual(
            sp.format_stars_title(
                "A MINIMUM OF 128 UNITS IS REQUIRED FOR DEGREE COMPLETION"
            ),
            "A minimum of 128 units is required for degree completion",
        )
        self.assertEqual(
            sp.format_stars_title("MAJOR REQUIREMENTS FOR B.A. ECONOMICS"),
            "Major requirements for B.A. economics",
        )
        self.assertEqual(
            sp.format_stars_title("2.0 CUMULATIVE GPA REQUIRED"),
            "2.0 cumulative GPA required",
        )
        self.assertEqual(
            sp.format_stars_title("Already Mixed Case Title"),
            "Already Mixed Case Title",
        )

    def test_group_requirement_sections_orders_categories(self):
        groups = sp.group_requirement_sections(self.data["sections"])
        labels = [group["label"] for group in groups]
        self.assertIn("General Ed", labels)
        self.assertIn("Major Requirements", labels)
        self.assertLess(
            labels.index("General Ed"),
            labels.index("Major Requirements"),
        )
        ge = next(group for group in groups if group["key"] == "general_education")
        self.assertTrue(
            {section["kind"] for section in ge["sections"]}
            <= {"writing", "ge", "language"}
        )

    def test_overall_banner_not_a_section(self):
        titles = [s["title"] for s in self.data["sections"]]
        self.assertNotIn("AT LEAST ONE REQUIREMENT HAS NOT BEEN SATISFIED", titles)

    def test_major_subrequirements(self):
        major = next(s for s in self.data["sections"] if s["kind"] == "major")
        self.assertEqual(len(major["subrequirements"]), 2)
        lower = major["subrequirements"][0]
        self.assertTrue(lower["met"])
        self.assertEqual(lower["select_from"], ["ECON 203", "ECON 205"])
        upper = major["subrequirements"][1]
        self.assertFalse(upper["met"])
        self.assertEqual(upper["select_from"], ["ECON 3**", "ECON 4**"])

    def test_course_extraction(self):
        major = next(s for s in self.data["sections"] if s["kind"] == "major")
        codes = [c["code"] for c in major["courses"]]
        self.assertIn("ECON 203", codes)
        econ = major["courses"][0]
        self.assertEqual(econ["units"], "4.0")
        self.assertTrue(econ["completed"])

    def test_in_progress_course(self):
        lang = next(s for s in self.data["sections"] if s["kind"] == "language")
        span = lang["courses"][0]
        self.assertTrue(span["in_progress"])

    def test_summary(self):
        summary = sp.summarize(self.data)
        self.assertEqual(summary["unit_percent"], round(72 / 128 * 100))
        self.assertEqual(summary["counts"]["outstanding"], 2)
        self.assertEqual(summary["counts"]["satisfied"], 1)
        self.assertEqual(summary["counts"]["in_progress"], 1)

    def test_term_label(self):
        self.assertEqual(sp.term_label("20263"), "Fall 2026")
        self.assertEqual(sp.term_label("20251"), "Spring 2025")

    def test_term_label_transfer(self):
        # 99993 is STARS' sentinel for transfer/AP credit, not a real term.
        self.assertEqual(sp.term_label("99993"), "Transfer")

    def test_multiline_needs_metric(self):
        # Some STARS PDFs put EARNED / IN-PROCESS / NEEDS on separate lines,
        # with a bare "IP" banner before the course list.
        text = "\n".join([
            DIV,
            "NO A MINIMUM OF 128 UNITS IS REQUIRED FOR DEGREE COMPLETION:",
            "    EARNED: 66.00 UNITS",
            "IN-PROCESS: 17.00 UNITS",
            "--> NEEDS:  45.00 UNITS",
            "IP",
            "      20263 BUAD280       3.0 RG >IPIntroduction to Financial Acc",
            DIV,
        ])
        data = sp.parse_stars(text)
        units_sec = next(s for s in data["sections"] if "128 UNITS" in s["title"])
        self.assertEqual(units_sec["needs"], "45.00 UNITS")
        self.assertEqual(units_sec["earned"], "66.00 UNITS")
        self.assertEqual(data["units"]["needs"], 45.0)
        buad = units_sec["courses"][0]
        self.assertEqual(buad["code"], "BUAD280")
        self.assertTrue(buad["in_progress"])
        self.assertEqual(buad["name"], "Introduction to Financial Acc")

    def test_major_from_program_code_line(self):
        # "486 Business Administration" ending at a newline (no "AT LEAST").
        text = "\n".join([
            "PROGRAM: 486                                   CATALOG YEAR: 20253",
            "BACHELOR OF SCIENCE",
            "STARS Report for JANE T DOE ID# 1234567",
            "486 Business Administration",
            "https://stars.usc.edu/example",
            "BUSINESS ADMINISTRATION",
            DIV,
            "PERTINENT DATA SECTION",
            "MINOR: Artificial Intelligence Applications                20261",
            "Current Class Level Junior",
            "Term of USC Entrance 20253",
            DIV,
            "NO MAJOR REQUIREMENTS FOR BUSINESS ADMINISTRATION - ACCOUNTING COURSES:",
            "IP-  1) COMPLETE BUAD280 AND BUAD281 NEEDS: 1 COURSE SELECT FROM: BUAD281",
            "20263 BUAD280 3.0 RG >IPIntroduction to Financial Acc",
            DIV,
            "NO REQUIRED UPPER DIVISION BUSINESS COURSES:",
            "-  2) COMPLETE 12 UNITS NEEDS: 12.00 UNITS",
            DIV,
        ])
        data = sp.parse_stars(text)
        self.assertEqual(data["header"]["major"], "Business Administration")
        self.assertEqual(
            data["header"]["minor"], "Artificial Intelligence Applications"
        )
        kinds = [s["kind"] for s in data["sections"]]
        self.assertIn("major", kinds)
        # Business-core block should classify as major, not "other".
        biz = next(
            s for s in data["sections"]
            if "UPPER DIVISION BUSINESS" in s["title"]
        )
        self.assertEqual(biz["kind"], "major")

    def test_empty_text_is_safe(self):
        data = sp.parse_stars("")
        self.assertEqual(data["sections"], [])

    def test_print_chrome_is_removed_before_parsing(self):
        raw = "\n".join([
            "20241 ECON203 4.0 B Principles of Microeconomics 1/1/26, 12:00 PM USC STARS Report",
            "1/1/26, 12:00 PM USC STARS Report",
            "https://stars.usc.edu/private/report 2/8",
            "Page 2 of 8",
        ])
        cleaned = sp._strip_page_chrome(raw, page_number=2)
        self.assertEqual(cleaned.strip(), "20241 ECON203 4.0 B Principles of Microeconomics")
        self.assertNotIn("stars.usc.edu", cleaned)

    def test_transcript_courses_are_canonical_and_deduplicated(self):
        data = sp.parse_stars(STARS_TEXT)
        courses = sp.transcript_courses(data)
        keys = [(c["term"], c["code"], c["grade"]) for c in courses]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertIn(("20241", "ECON 203", "A"), keys)


# Course rows shaped like pypdf's flattened STARS output, exercising the
# real-world quirks: ">IP" glued to the name, and right-aligned metric columns
# ("NEEDS:", "SELECT FROM:") landing after the course name.
GLUED_FLAG_TEXT = "\n".join([
    DIV,
    "NO MAJOR REQUIREMENTS FOR B.A. ECONOMICS: EARNED: 4.0 UNITS "
    "--> NEEDS: 8.0 UNITS "
    "-  1) REQUIRED COURSE WORK NEEDS: 2 COURSES "
    "SELECT FROM: ECON 203 ECON 303 "
    "20242 ECON 205 3.3 TR Principles of Macroeconomics "
    "20263 ECON 305 4.0 RG >IPIntermediate Macroeconomic Th "
    "99993 TRNSFR WORK 38.0 TR Total Transfer Units",
    DIV,
])


class TestStarsParserRealWorld(unittest.TestCase):
    """Regression tests for parsing quirks seen in real STARS PDFs."""

    def setUp(self):
        data = sp.parse_stars(GLUED_FLAG_TEXT)
        self.major = next(s for s in data["sections"] if s["kind"] == "major")
        self.sub = self.major["subrequirements"][0]
        self.by_code = {c["code"]: c for c in self.sub["courses"]}

    def test_glued_ip_flag_stripped_from_name(self):
        econ305 = self.by_code["ECON 305"]
        self.assertTrue(econ305["in_progress"])
        self.assertIn("IP", econ305["course_flags"])
        self.assertFalse(econ305["name"].startswith(">"))
        self.assertFalse(econ305["name"].upper().startswith("IP"))
        self.assertIn("Intermediate", econ305["name"])

    def test_course_name_does_not_bleed_metrics(self):
        econ205 = self.by_code["ECON 205"]
        for junk in ("NEEDS:", "SELECT FROM:", "COURSES"):
            self.assertNotIn(junk, econ205["name"])
        self.assertEqual(econ205["name"], "Principles of Macroeconomics")

    def test_transfer_sentinel_labelled(self):
        trnsfr = self.by_code["TRNSFR WORK"]
        self.assertEqual(trnsfr["term_label"], "Transfer")
        self.assertTrue(trnsfr["transfer"])


class TestApplyOverrides(unittest.TestCase):
    def setUp(self):
        self.data = sp.parse_stars(STARS_TEXT)

    def test_header_and_units_override(self):
        updated, changed = sp.apply_overrides(
            self.data,
            header={"major": "Political Science", "minor": ""},
            units={"needs": 12.0},
        )
        self.assertEqual(updated["header"]["major"], "Political Science")
        self.assertIsNone(updated["header"]["minor"])
        self.assertEqual(updated["units"]["needs"], 12.0)
        self.assertIn("Major", changed)
        self.assertIn("Minor", changed)
        self.assertIn("Units needed", changed)
        self.assertEqual(updated["overrides"], changed)

    def test_section_and_sub_status_override(self):
        major_idx = next(
            i for i, s in enumerate(self.data["sections"]) if s["kind"] == "major"
        )
        updated, changed = sp.apply_overrides(
            self.data,
            section_statuses={major_idx: "OK"},
            sub_states={(major_idx, 1): "met"},  # upper division was outstanding
        )
        major = updated["sections"][major_idx]
        self.assertEqual(major["status"], "OK")
        self.assertTrue(major["subrequirements"][1]["met"])
        self.assertFalse(major["subrequirements"][1]["in_progress"])
        self.assertTrue(changed)


class TestOutstandingItems(unittest.TestCase):
    def setUp(self):
        self.data = sp.parse_stars(STARS_TEXT)
        self.items = sp.outstanding_items(self.data)

    def test_lists_unmet_subrequirements(self):
        # The major's upper-division electives subgroup is unmet and should
        # appear with its "select from" options.
        details = [i["detail"] for i in self.items]
        self.assertTrue(any("UPPER DIVISION" in (d or "") for d in details))
        upper = next(i for i in self.items if "UPPER DIVISION" in (i["detail"] or ""))
        self.assertIn("ECON 3**", upper["options"])
        self.assertEqual(upper["kind"], "major")

    def test_excludes_satisfied_and_in_progress(self):
        # The GE requirement is satisfied and the language requirement is in
        # progress, so neither should surface as outstanding.
        reqs = " ".join(i["requirement"] or "" for i in self.items)
        self.assertNotIn("GENERAL EDUCATION", reqs)
        self.assertNotIn("FOREIGN LANGUAGE", reqs)

    def test_empty_when_no_report(self):
        self.assertEqual(sp.outstanding_items({}), [])
        self.assertEqual(sp.outstanding_items({"sections": []}), [])


class TestCatalogueParsers(unittest.TestCase):
    def test_parse_catalogues(self):
        cats = cat.parse_catalogues(HOMEPAGE_HTML)
        self.assertEqual(len(cats), 3)
        self.assertEqual(cats[0]["catoid"], 22)
        self.assertFalse(cats[0]["archived"])
        self.assertTrue(cats[1]["archived"])

    def test_pick_current(self):
        current = cat.pick_current(cat.parse_catalogues(HOMEPAGE_HTML))
        self.assertEqual(current["catoid"], 22)
        self.assertEqual(current["label"], "2026-2027")

    def test_pick_current_newest_when_none_selected(self):
        html = HOMEPAGE_HTML.replace("selected>USC", ">USC")
        current = cat.pick_current(cat.parse_catalogues(html))
        self.assertEqual(current["year_start"], 2026)

    def test_parse_program(self):
        prog = cat.parse_program(PROGRAM_HTML)
        self.assertEqual(prog["title"], "Economics (BA)")
        self.assertEqual(prog["total_units"], 48)
        self.assertIn("ECON 203g", prog["course_codes"])
        self.assertEqual(len(prog["requirements"]), 4)
        note_blocks = [r for r in prog["requirements"] if r["notes"]]
        self.assertTrue(note_blocks)

    def test_parse_program_ajax_fragment(self):
        prog = cat.parse_program(AJAX_PROGRAM_HTML)
        self.assertEqual(prog["title"], "Political Economy (BA)")
        self.assertEqual(prog["total_units"], 48)
        self.assertIn("ECON 203g", prog["course_codes"])
        self.assertIn("ECON 303", prog["course_codes"])

    def test_parse_program_index(self):
        programs = cat.parse_program_index(PROGRAM_INDEX_HTML)
        self.assertEqual(len(programs), 4)
        by_title = {p["title"]: p for p in programs}
        self.assertEqual(by_title["Political Economy (BA)"]["poid"], 31777)
        self.assertEqual(by_title["Business Finance Minor"]["poid"], 31599)

    def test_rank_program_matches(self):
        programs = cat.parse_program_index(PROGRAM_INDEX_HTML)
        pe = cat.rank_program_matches(programs, "Political Economy", kind="major")
        self.assertEqual(pe[0]["poid"], 31777)
        minor = cat.rank_program_matches(
            programs, "Business Finance", kind="minor"
        )
        self.assertEqual(minor[0]["poid"], 31599)
        ba = cat.rank_program_matches(
            programs, "Business Administration", kind="major"
        )
        self.assertEqual(ba[0]["poid"], 31591)

    def test_rank_prefers_minor_over_finance_concentration(self):
        # Full shipped index: "Business Finance" minor must beat
        # "Business Administration (Finance) (BS)".
        client = CatalogueClient()
        hits = client.resolve_program(22, "Business Finance", kind="minor")
        self.assertEqual(hits[0]["poid"], 31599)
        self.assertEqual(hits[0]["title"], "Business Finance Minor")

    def test_bundled_program_index(self):
        client = CatalogueClient()
        payload = client.load_program_index(22)
        self.assertIsNotNone(payload)
        self.assertGreaterEqual(payload["count"], 1100)
        matches = client.resolve_program(22, "Political Economy")
        self.assertEqual(matches[0]["poid"], 31777)


class TestCatalogueClient(unittest.TestCase):
    def test_client_has_no_network_access(self):
        client = CatalogueClient()
        for name in ("session", "_fetch", "resolve_catalogues",
                     "search_programs", "fetch_program"):
            self.assertFalse(hasattr(client, name), name)

    def test_newest_imported_year_becomes_current(self):
        from usc_alarm import catalogue_imports

        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "c.db")
            catalogue_imports.register_catalogue_year(
                storage, catoid=23, catalogue_label="2027-2028"
            )
            meta = storage.get_catalogue_meta()
            self.assertEqual(meta["current_catoid"], 23)
            self.assertEqual(meta["current_label"], "2027-2028")
            # An older year (a student on an earlier catalogue) is only added.
            catalogue_imports.register_catalogue_year(
                storage, catoid=21, catalogue_label="2025-2026"
            )
            meta = storage.get_catalogue_meta()
            self.assertEqual(meta["current_catoid"], 23)
            self.assertEqual(
                [r["catoid"] for r in meta["catalogues"] if r.get("current")], [23]
            )
            self.assertIn(21, [r["catoid"] for r in meta["catalogues"]])
            storage.close()

    def test_resolve_program_local(self):
        client = CatalogueClient()
        matches = client.resolve_program(22, "Political Economy")
        self.assertEqual(matches[0]["poid"], 31777)

    def test_programs_list_url(self):
        client = CatalogueClient()
        url = client.programs_list_url(22)
        self.assertIn("content.php?catoid=22", url)
        self.assertIn("navoid=9396", url)

        with tempfile.TemporaryDirectory() as tmp:
            imported = CatalogueClient(data_dir=Path(tmp))
            imported.save_program_index_from_html(
                '<a href="preview_program.php?catoid=21&amp;poid=1">'
                "Test Program</a>",
                catoid=21,
                label="2025-2026",
                source_navoid=8123,
            )
            self.assertIn("navoid=8123", imported.programs_list_url(21))

    def test_search_url_encodes(self):
        client = CatalogueClient()
        url = client.search_url(22, "political economy")
        self.assertIn("cur_cat_oid=22", url)
        self.assertIn("political+economy", url)


class TestDegreeCompare(unittest.TestCase):
    def test_normalize_code(self):
        self.assertEqual(dc.normalize_code("ECON 203g"), "ECON203")
        self.assertEqual(dc.normalize_code("IR 210gw"), "IR210")
        self.assertEqual(dc.normalize_code("ECON351"), "ECON351")
        self.assertEqual(dc.normalize_code("ECON 3**"), "ECON3**")

    def test_compare_program(self):
        prog = cat.parse_program(PROGRAM_HTML)
        prog["url"] = "https://catalogue.usc.edu/x"
        section = {
            "select_from": ["ECON 203", "ECON 351", "ECON 3**"],
            "subrequirements": [],
        }
        result = dc.compare_program(section, prog)
        self.assertEqual(result["matched"], ["ECON 203"])
        self.assertEqual(result["missing"], ["ECON 351"])
        self.assertEqual(result["wildcards"], ["ECON 3**"])
        self.assertTrue(result["warnings"])

    def test_compare_no_catalogue_courses(self):
        section = {"select_from": ["ECON 203"], "subrequirements": []}
        result = dc.compare_program(section, {"title": "x", "course_codes": []})
        self.assertTrue(any("no course list" in w for w in result["warnings"]))


class TestDegreeStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "t.db")
        self.uid = self.storage.create_user("jane", "password123").id

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema_version(self):
        with self.storage._connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, storage_module.SCHEMA_VERSION)

    def test_stars_report_roundtrip(self):
        data = sp.parse_stars(STARS_TEXT)
        summary = sp.summarize(data)
        self.storage.save_stars_report(
            self.uid, filename="stars.pdf", catalog_year="2026-2027",
            summary=summary, data=data,
        )
        got = self.storage.get_stars_report(self.uid)
        self.assertEqual(got["filename"], "stars.pdf")
        self.assertEqual(got["catalog_year"], "2026-2027")
        self.assertEqual(got["summary"]["counts"]["outstanding"], 2)
        self.assertEqual(len(got["data"]["sections"]), len(data["sections"]))

    def test_stars_report_replaced(self):
        self.storage.save_stars_report(
            self.uid, filename="a.pdf", catalog_year="2025-2026",
            summary={}, data={"sections": []},
        )
        self.storage.save_stars_report(
            self.uid, filename="b.pdf", catalog_year="2026-2027",
            summary={}, data={"sections": []},
        )
        got = self.storage.get_stars_report(self.uid)
        self.assertEqual(got["filename"], "b.pdf")

    def test_clear_stars_report(self):
        self.storage.save_stars_report(
            self.uid, filename="a.pdf", catalog_year=None,
            summary={}, data={},
        )
        self.assertTrue(self.storage.clear_stars_report(self.uid))
        self.assertIsNone(self.storage.get_stars_report(self.uid))
        self.assertFalse(self.storage.clear_stars_report(self.uid))

    def test_stars_report_cascades_on_user_delete(self):
        self.storage.save_stars_report(
            self.uid, filename="a.pdf", catalog_year=None,
            summary={}, data={},
        )
        # Root admin can't be deleted; make a second user to delete.
        other = self.storage.create_user("bob", "password123").id
        self.storage.save_stars_report(
            other, filename="b.pdf", catalog_year=None, summary={}, data={},
        )
        self.storage.delete_user(other)
        self.assertIsNone(self.storage.get_stars_report(other))
        self.assertIsNotNone(self.storage.get_stars_report(self.uid))

    def test_catalogue_meta_roundtrip(self):
        cats = cat.parse_catalogues(HOMEPAGE_HTML)
        self.storage.save_catalogue_meta(
            current_catoid=22, current_label="2026-2027", catalogues=cats,
        )
        meta = self.storage.get_catalogue_meta()
        self.assertEqual(meta["current_catoid"], 22)
        self.assertEqual(len(meta["catalogues"]), 3)

    def test_cached_program_roundtrip(self):
        prog = cat.parse_program(PROGRAM_HTML)
        self.storage.save_cached_program(
            22, 12345, title=prog["title"], data=prog,
        )
        got = self.storage.get_cached_program(22, 12345)
        self.assertEqual(got["title"], "Economics (BA)")
        self.assertEqual(got["data"]["total_units"], 48)
        self.assertIsNone(self.storage.get_cached_program(22, 999))

    def test_reopen_preserves_data(self):
        self.storage.save_stars_report(
            self.uid, filename="a.pdf", catalog_year=None,
            summary={}, data={"sections": []},
        )
        reopened = Storage(Path(self.tmp.name) / "t.db")
        self.assertIsNotNone(reopened.get_stars_report(self.uid))

    def test_stars_draft_roundtrip_and_clear(self):
        data = sp.parse_stars(STARS_TEXT)
        self.storage.save_stars_draft(
            self.uid, filename="stars.pdf", source="upload",
            data=data, original=data,
        )
        draft = self.storage.get_stars_draft(self.uid)
        self.assertEqual(draft["source"], "upload")
        self.assertEqual(draft["filename"], "stars.pdf")
        self.assertEqual(draft["data"]["header"]["major"], "ECONOMICS")
        self.assertTrue(self.storage.clear_stars_draft(self.uid))
        self.assertIsNone(self.storage.get_stars_draft(self.uid))


class DegreeWebTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "t.db")
        # Seed a fresh catalogue year so routes never hit the network.
        self.storage.save_catalogue_meta(
            current_catoid=22, current_label="2026-2027",
            catalogues=cat.parse_catalogues(HOMEPAGE_HTML),
        )
        self.app = create_app(storage=self.storage, start_poller=False)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

        self.app.catalogue = CatalogueClient(
            data_dir=self.storage.db_path.parent,
        )
        # Degree comparisons consume only explicitly imported program pages.
        economics = cat.parse_program(PROGRAM_HTML)
        economics.update({
            "title": "Economics (BA)",
            "catoid": 22,
            "poid": 31776,
            "url": self.app.catalogue.program_url(22, 31776),
            "source_sha256": "a" * 64,
        })
        mathematics = {
            "title": "Mathematics Minor",
            "catoid": 22,
            "poid": 31857,
            "url": self.app.catalogue.program_url(22, 31857),
            "requirements": [],
            "courses": [],
            "course_codes": [],
            "total_units": None,
            "source_sha256": "b" * 64,
        }
        for poid, program in ((31776, economics), (31857, mathematics)):
            self.storage.save_cached_program(
                22, poid, title=program["title"], data=program
            )

    def tearDown(self):
        self.tmp.cleanup()

    def csrf(self):
        with self.client.session_transaction() as sess:
            return sess.get("csrf_token", "")

    def post(self, url, data=None, **kwargs):
        data = dict(data or {})
        if "csrf_token" not in data:
            self.client.get("/login")
            data["csrf_token"] = self.csrf()
        return self.client.post(url, data=data, **kwargs)

    def register(self, username="jane"):
        return self.post("/register", data={
            "username": username, "email": f"{username}@example.com",
            "password": "password123", "confirm_password": "password123",
        }, follow_redirects=True)

    def test_degree_requires_login(self):
        self.storage.set_setting("hide_plan", "0")
        resp = self.client.get("/degree")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])
        plan = self.client.get("/plan")
        self.assertEqual(plan.status_code, 302)
        self.assertIn("/login", plan.headers["Location"])

    def test_degree_empty_state(self):
        self.register()
        alias = self.client.get("/degree")
        self.assertEqual(alias.status_code, 302)
        self.assertTrue(alias.headers["Location"].endswith("/plan"))
        resp = self.client.get("/plan")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Explore your report", resp.data)
        self.assertIn(b"STARS report (PDF)", resp.data)

    def test_degree_renders_report(self):
        self.register()
        data = sp.parse_stars(STARS_TEXT)
        uid = self.storage.get_user_by_username("jane").id
        self.storage.save_stars_report(
            uid, filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=sp.summarize(data), data=data,
        )
        resp = self.client.get("/plan")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Explore your report", resp.data)
        self.assertIn(b"Satisfied", resp.data)
        self.assertIn(b"Catalogue source check", resp.data)
        self.assertIn(b"Recheck source", resp.data)
        self.assertIn(b"ECONOMICS", resp.data.upper())
        self.assertIn(b"Edit report", resp.data)
        self.assertIn(b'data-requirement-filter="attention"', resp.data)
        self.assertIn(b'id="catalogue-verification"', resp.data)
        self.assertIn(b'class="degree-report-menu"', resp.data)
        self.assertNotIn(b"degree-requirement is-open", resp.data)

    def test_missing_stars_catalogue_uses_current_year_for_browsing_only(self):
        self.register()
        data = sp.parse_stars(STARS_TEXT)
        data["header"]["catalog_year_label"] = "2030-2031"
        summary = sp.summarize(data)
        uid = self.storage.get_user_by_username("jane").id
        self.storage.save_catalogue_meta(
            current_catoid=22,
            current_label="2026-2027",
            catalogues=[
                {
                    "catoid": 22,
                    "label": "2026-2027",
                    "archived": False,
                }
            ],
        )
        self.storage.save_stars_report(
            uid,
            filename="stars.pdf",
            catalog_year="2030-2031",
            summary=summary,
            data=data,
        )

        response = self.client.get("/plan")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"USC Catalogue 2030-2031 is not available", response.data)
        self.assertIn(b"Showing 2026-2027 for browsing only", response.data)
        self.assertIn(b'<span class="badge checking">Needs review</span>', response.data)
        self.assertNotIn(b'<span class="badge expanded">Verified</span>', response.data)
        self.assertIn(
            b'disabled title="The exact STARS catalogue year is unavailable"',
            response.data,
        )

        blocked = self.post(
            "/degree/catalogue",
            data={
                "keyword": "ECONOMICS",
                "kind": "major",
                "section_index": "0",
            },
            follow_redirects=True,
        )
        self.assertIn(b"not available for exact verification", blocked.data)
        saved = self.storage.get_stars_report(uid)
        self.assertEqual(saved["summary"].get("catalogue_checks") or [], [])

    def test_errored_catalogue_check_is_needs_review_not_verified(self):
        self.register()
        data = sp.parse_stars(STARS_TEXT)
        summary = sp.summarize(data)
        summary["catalogue_checks"] = [
            {
                "kind": "major",
                "keyword": data["header"]["major"],
                "section_index": 0,
                "checked_at": "2026-07-16T12:00:00+00:00",
                "catoid": 22,
                "poid": None,
                "program_title": None,
                "program_url": None,
                "comparison": None,
                "error": "More than one catalogue program matched.",
                "candidates": [{"poid": 1, "title": "Candidate"}],
            }
        ]
        uid = self.storage.get_user_by_username("jane").id
        self.storage.save_stars_report(
            uid,
            filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=summary,
            data=data,
        )

        response = self.client.get("/plan")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"More than one catalogue program matched", response.data)
        self.assertIn(b'<span class="badge checking">Needs review</span>', response.data)
        self.assertNotIn(b'<span class="badge expanded">Verified</span>', response.data)

    def test_confirm_does_not_auto_check_a_fallback_catalogue(self):
        self.register()
        data = sp.parse_stars(STARS_TEXT)
        data["header"]["catalog_year_label"] = "2030-2031"
        uid = self.storage.get_user_by_username("jane").id
        self.storage.save_catalogue_meta(
            current_catoid=22,
            current_label="2026-2027",
            catalogues=[
                {
                    "catoid": 22,
                    "label": "2026-2027",
                    "archived": False,
                }
            ],
        )
        self.storage.save_stars_draft(
            uid,
            filename="stars.pdf",
            source="upload",
            data=data,
            original=data,
        )
        units = data["units"]

        with patch.object(self.app.catalogue, "fetch_program", create=True) as fetch_program:
            response = self.post(
                "/degree/confirm",
                data={
                    "student_name": data["header"]["student_name"],
                    "degree": data["header"]["degree"],
                    "major": data["header"]["major"],
                    "minor": data["header"].get("minor") or "",
                    "catalog_year_label": "2030-2031",
                    "class_level": data["header"].get("class_level") or "",
                    "units_required": str(units.get("required") or ""),
                    "units_earned": str(units.get("earned") or ""),
                    "units_in_process": str(units.get("in_process") or ""),
                    "units_needs": str(units.get("needs") or ""),
                },
                follow_redirects=True,
            )

        fetch_program.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Showing 2026-2027 for browsing only", response.data)
        saved = self.storage.get_stars_report(uid)
        self.assertEqual(saved["summary"].get("catalogue_checks") or [], [])

    def test_upload_goes_to_confirm_not_saved(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        # Minimal PDF isn't needed — seed a draft via the parse path using
        # a synthetic upload by posting after saving a draft-like flow:
        # exercise the confirm route with a storage draft instead.
        data = sp.parse_stars(STARS_TEXT)
        self.storage.save_stars_draft(
            uid, filename="stars.pdf", source="upload",
            data=data, original=data,
        )
        self.assertIsNone(self.storage.get_stars_report(uid))
        resp = self.client.get("/degree/confirm")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Confirm your STARS report", resp.data)
        self.assertIn(b'name="major"', resp.data)
        self.assertIn(b"ECONOMICS", resp.data)

    def test_confirm_saves_with_overrides(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        data = sp.parse_stars(STARS_TEXT)
        self.storage.save_stars_draft(
            uid, filename="stars.pdf", source="upload",
            data=data, original=data,
        )
        resp = self.post("/degree/confirm", data={
            "student_name": "Jane Doe",
            "degree": data["header"]["degree"],
            "major": "Political Science",
            "minor": data["header"].get("minor") or "",
            "catalog_year_label": data["header"]["catalog_year_label"],
            "class_level": data["header"].get("class_level") or "",
            "units_required": "128",
            "units_earned": "72",
            "units_in_process": "19",
            "units_needs": "40",
        }, follow_redirects=True)
        self.assertIn(b"override", resp.data.lower())
        report = self.storage.get_stars_report(uid)
        self.assertIsNotNone(report)
        self.assertEqual(report["data"]["header"]["major"], "Political Science")
        self.assertEqual(report["data"]["units"]["needs"], 40.0)
        self.assertIsNone(self.storage.get_stars_draft(uid))
        self.assertIn(b"Includes overrides", resp.data)
        self.assertIn(b"Political Science", resp.data)

    def test_edit_opens_confirm_from_saved_report(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        data = sp.parse_stars(STARS_TEXT)
        self.storage.save_stars_report(
            uid, filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=sp.summarize(data), data=data,
        )
        resp = self.client.get("/degree/edit", follow_redirects=True)
        self.assertIn(b"Edit your STARS report", resp.data)
        draft = self.storage.get_stars_draft(uid)
        self.assertEqual(draft["source"], "edit")

    def test_confirm_cancel_discards_draft(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        data = sp.parse_stars(STARS_TEXT)
        self.storage.save_stars_draft(
            uid, filename="stars.pdf", source="upload",
            data=data, original=data,
        )
        resp = self.post("/degree/confirm/cancel", follow_redirects=True)
        self.assertIn(b"discarded", resp.data.lower())
        self.assertIsNone(self.storage.get_stars_draft(uid))
        self.assertIsNone(self.storage.get_stars_report(uid))

    def test_crosscheck_targets_use_header_names(self):
        # Cross-check keywords should be the clean program names from the STARS
        # header ("ECONOMICS", "Mathematics"), not the verbose section titles.
        self.register()
        data = sp.parse_stars(STARS_TEXT)
        uid = self.storage.get_user_by_username("jane").id
        self.storage.save_stars_report(
            uid, filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=sp.summarize(data), data=data,
        )
        resp = self.client.get("/plan")
        self.assertIn(b'value="ECONOMICS"', resp.data)
        self.assertIn(b'value="Mathematics"', resp.data)
        # The long requirement title must not be used as a search keyword.
        self.assertNotIn(b'value="MAJOR REQUIREMENTS FOR', resp.data)
        # Local index should resolve clean names to catalogue program URLs.
        self.assertIn(b"Economics (BA)", resp.data)
        self.assertIn(b"poid=31776", resp.data)
        self.assertIn(b"Open program", resp.data)

    def test_upload_rejects_non_pdf(self):
        self.register()
        import io
        resp = self.post("/degree/stars", data={
            "stars_pdf": (io.BytesIO(b"hello"), "notes.txt"),
        }, content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"Upload the STARS report as a PDF", resp.data)

    def test_upload_rejects_unreadable_pdf(self):
        self.register()
        import io
        resp = self.post("/degree/stars", data={
            "stars_pdf": (io.BytesIO(b"%PDF-1.4 not really a pdf"), "x.pdf"),
        }, content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"Couldn", resp.data)  # "Couldn't read that PDF..."

    def test_upload_rejects_valid_but_non_stars_pdf(self):
        # A real, parseable PDF that contains no STARS requirements.
        self.register()
        import io
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        buf = io.BytesIO()
        writer.write(buf)
        resp = self.post("/degree/stars", data={
            "stars_pdf": (io.BytesIO(buf.getvalue()), "blank.pdf"),
        }, content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"didn", resp.data)  # "...didn't look like a STARS report"
        self.assertIsNone(
            self.storage.get_stars_report(
                self.storage.get_user_by_username("jane").id
            )
        )

    def test_upload_rejects_oversized(self):
        self.register()
        import io
        blob = b"%PDF-1.4" + b"0" * (8 * 1024 * 1024 + 100)
        resp = self.post("/degree/stars", data={
            "stars_pdf": (io.BytesIO(blob), "big.pdf"),
        }, content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"too large", resp.data)

    def test_clear_without_report(self):
        self.register()
        resp = self.post("/degree/stars/clear", follow_redirects=True)
        self.assertIn(b"No STARS report to remove", resp.data)

    def test_catalogue_blocked_is_graceful(self):
        self.register()
        data = sp.parse_stars(STARS_TEXT)
        uid = self.storage.get_user_by_username("jane").id
        self.storage.save_stars_report(
            uid, filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=sp.summarize(data), data=data,
        )
        # With a shipped index, unknown names fail locally (no WAF search).
        resp = self.post("/degree/catalogue", data={
            "keyword": "zzzznonexistentprogram",
            "kind": "major",
            "section_index": "-1",
        }, follow_redirects=True)
        self.assertIn(b"No catalogue program matched", resp.data)

    def test_catalogue_reverify_via_local_index(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        data = sp.parse_stars(STARS_TEXT)
        political_economy = cat.parse_program(AJAX_PROGRAM_HTML)
        political_economy.update({
            "title": "Political Economy (BA)",
            "catoid": 22,
            "poid": 31777,
            "url": self.app.catalogue.program_url(22, 31777),
            "source_sha256": "c" * 64,
        })
        self.storage.save_cached_program(
            22,
            31777,
            title=political_economy["title"],
            data=political_economy,
        )
        self.storage.save_stars_report(
            uid, filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=sp.summarize(data), data=data,
        )
        major_idx = next(
            i for i, section in enumerate(data["sections"])
            if section.get("kind") == "major"
        )
        resp = self.post("/degree/catalogue", data={
            "keyword": "Political Economy",
            "kind": "major",
            "section_index": str(major_idx),
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Recheck source", resp.data)
        self.assertIn(b"Political Economy (BA)", resp.data)
        report = self.storage.get_stars_report(uid)
        checks = report["summary"].get("catalogue_checks") or []
        self.assertTrue(any(c.get("program_title") == "Political Economy (BA)" for c in checks))

    def test_catalogue_reverify_never_server_fetches_missing_program_page(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        data = sp.parse_stars(STARS_TEXT)
        self.storage.save_stars_report(
            uid,
            filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=sp.summarize(data),
            data=data,
        )
        with patch.object(self.app.catalogue, "fetch_program", create=True) as fetch:
            response = self.post(
                "/degree/catalogue",
                data={
                    "keyword": "Political Economy",
                    "kind": "major",
                    "section_index": "0",
                },
                follow_redirects=True,
            )

        fetch.assert_not_called()
        # Index exists for the STARS year, but the program requirements page
        # itself has not been imported yet.
        self.assertIn(b"requirement page has not been imported", response.data)
        self.assertIn(b"matching catalogue year", response.data)

    def test_catalogue_comparison_includes_every_major_stars_section(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        data = sp.parse_stars(STARS_TEXT)
        data["sections"].append({
            "title": "ADDITIONAL MAJOR REQUIREMENTS",
            "kind": "major",
            "status": "NO",
            "select_from": ["ECON 499"],
            "subrequirements": [],
            "courses": [],
        })
        self.storage.save_stars_report(
            uid,
            filename="stars.pdf",
            catalog_year=data["header"]["catalog_year_label"],
            summary=sp.summarize(data),
            data=data,
        )
        major_index = next(
            index
            for index, section in enumerate(data["sections"])
            if section.get("kind") == "major"
        )

        self.post(
            "/degree/catalogue",
            data={
                "keyword": "ECONOMICS",
                "kind": "major",
                "section_index": str(major_index),
            },
            follow_redirects=True,
        )

        report = self.storage.get_stars_report(uid)
        check = next(
            row
            for row in report["summary"]["catalogue_checks"]
            if row["kind"] == "major"
        )
        self.assertIn("ECON 499", check["comparison"]["missing"])
        self.assertGreaterEqual(len(check["section_indices"]), 2)

    def test_confirm_auto_verifies_catalogue(self):
        self.register()
        uid = self.storage.get_user_by_username("jane").id
        data = sp.parse_stars(STARS_TEXT)
        self.storage.save_stars_draft(
            uid, filename="stars.pdf", source="upload",
            data=data, original=data,
        )
        units = data["units"]
        resp = self.post("/degree/confirm", data={
            "student_name": data["header"]["student_name"],
            "degree": data["header"]["degree"],
            "major": data["header"]["major"],
            "minor": data["header"].get("minor") or "",
            "catalog_year_label": data["header"]["catalog_year_label"],
            "class_level": data["header"].get("class_level") or "",
            "units_required": str(units.get("required") or ""),
            "units_earned": str(units.get("earned") or ""),
            "units_in_process": str(units.get("in_process") or ""),
            "units_needs": str(units.get("needs") or ""),
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"matched offline catalogue sources", resp.data.lower())
        report = self.storage.get_stars_report(uid)
        checks = report["summary"].get("catalogue_checks") or []
        self.assertGreaterEqual(len(checks), 1)
        self.assertTrue(
            all(check.get("program_source_sha256") for check in checks)
        )
        self.assertIn(b"Recheck source", resp.data)

        cached = self.storage.get_cached_program(22, 31776)
        changed = dict(cached["data"])
        changed["source_sha256"] = "d" * 64
        self.storage.save_cached_program(
            22, 31776, title=cached["title"], data=changed
        )
        stale = self.client.get("/plan")
        self.assertIn(b'<span class="badge checking">Needs review</span>', stale.data)
        self.assertNotIn(b'<span class="badge expanded">Verified</span>', stale.data)


if __name__ == "__main__":
    unittest.main()
