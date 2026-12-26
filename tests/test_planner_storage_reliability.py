"""Concurrency and cache-invalidation guarantees for planner persistence."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from usc_alarm import storage as storage_module
from usc_alarm.storage import (
    PLANNER_JOB_LEASE_EXPIRED,
    PLANNER_JOB_LEASE_SECONDS,
    Storage,
)


class PlannerStorageReliabilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "planner-reliability.db"
        self.storage = Storage(self.db_path)
        self.user_one = self.storage.create_user("planner-one", "password123").id
        self.user_two = self.storage.create_user("planner-two", "password123").id

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _scenario(self, user_id: int, *, status: str = "complete") -> int:
        return self.storage.save_plan_scenario(
            user_id,
            name="Graduation plan",
            input_hash=f"hash-{user_id}-{status}",
            status=status,
            result={"scenarios": []},
        )

    def _job_row(self, job_id: int) -> sqlite3.Row:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM planner_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            self.assertIsNotNone(row)
            return row
        finally:
            conn.close()

    def test_concurrent_claims_allow_exactly_one_running_job(self) -> None:
        first = self.storage.create_planner_job(self.user_one, "first")
        second = self.storage.create_planner_job(self.user_two, "second")
        barrier = threading.Barrier(2)

        def claim(job_id: int, user_id: int) -> bool:
            barrier.wait(timeout=5)
            return self.storage.start_planner_job(job_id, user_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(
                lambda args: claim(*args),
                [(first, self.user_one), (second, self.user_two)],
            ))

        self.assertEqual(sorted(outcomes), [False, True])
        statuses = [self._job_row(first)["status"], self._job_row(second)["status"]]
        self.assertEqual(statuses.count("running"), 1)
        self.assertEqual(statuses.count("pending"), 1)

    def test_expired_running_job_is_failed_and_releases_claim(self) -> None:
        abandoned = self.storage.create_planner_job(self.user_one, "abandoned")
        self.assertTrue(self.storage.start_planner_job(abandoned, self.user_one))
        expired_at = (
            datetime.now(timezone.utc)
            - timedelta(seconds=PLANNER_JOB_LEASE_SECONDS + 1)
        ).isoformat()
        with self.storage._connect() as conn:
            conn.execute(
                "UPDATE planner_jobs SET started_at = ? WHERE id = ?",
                (expired_at, abandoned),
            )

        replacement = self.storage.create_planner_job(self.user_two, "replacement")
        self.assertTrue(self.storage.start_planner_job(replacement, self.user_two))

        abandoned_row = self._job_row(abandoned)
        self.assertEqual(abandoned_row["status"], "failed")
        self.assertEqual(abandoned_row["error_summary"], PLANNER_JOB_LEASE_EXPIRED)
        self.assertIsNotNone(abandoned_row["completed_at"])
        self.assertEqual(self._job_row(replacement)["status"], "running")

        # A worker that wakes after losing its lease must not overwrite the
        # recovery result (or attach a late scenario to the abandoned job).
        self.storage.finish_planner_job(
            abandoned, self.user_one, scenario_id=999
        )
        self.assertEqual(self._job_row(abandoned)["status"], "failed")
        self.assertIsNone(self._job_row(abandoned)["result_scenario_id"])

    def test_selected_scenario_persists_and_is_user_scoped(self) -> None:
        first = self._scenario(self.user_one)
        second = self._scenario(self.user_two)
        self.assertEqual(
            self.storage.get_plan_scenario(first, self.user_one)[
                "selected_scenario_key"
            ],
            "recommended",
        )

        self.assertFalse(
            self.storage.select_plan_scenario(first, self.user_two, "lighter")
        )
        self.assertTrue(
            self.storage.select_plan_scenario(first, self.user_one, "Faster")
        )
        reopened = Storage(self.db_path)
        self.assertEqual(
            reopened.get_plan_scenario(first, self.user_one)[
                "selected_scenario_key"
            ],
            "faster",
        )
        self.assertIsNone(reopened.get_plan_scenario(first, self.user_two))
        self.assertEqual(
            reopened.get_plan_scenario(second, self.user_two)[
                "selected_scenario_key"
            ],
            "recommended",
        )

        invalid = ("", " ", "../faster", "faster!", "x" * 81)
        for scenario_key in invalid:
            with self.subTest(scenario_key=scenario_key), self.assertRaises(
                ValueError
            ):
                reopened.select_plan_scenario(
                    first, self.user_one, scenario_key
                )
        self.assertEqual(
            reopened.get_plan_scenario(first, self.user_one)[
                "selected_scenario_key"
            ],
            "faster",
        )

    def test_reopen_old_plan_table_adds_selected_scenario_key(self) -> None:
        scenario_id = self._scenario(self.user_one)
        with self.storage._connect() as conn:
            conn.execute(
                "ALTER TABLE plan_scenarios DROP COLUMN selected_scenario_key"
            )
            conn.execute("PRAGMA user_version = 10")

        reopened = Storage(self.db_path)
        with reopened._connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(plan_scenarios)")
            }
        migrated = reopened.get_plan_scenario(scenario_id, self.user_one)
        self.assertEqual(version, storage_module.SCHEMA_VERSION)
        self.assertIn("selected_scenario_key", columns)
        self.assertEqual(migrated["selected_scenario_key"], "recommended")

    def test_profile_noop_preserves_plan_but_semantic_change_stales_it(self) -> None:
        profile = {
            "target_term": 20273,
            "priority": "balanced",
            "max_units": 16,
            "min_units": 12,
            "summer_preference": "maybe",
            "preferences": {"avoid_friday": True, "unavailable": [20272]},
        }
        self.storage.save_plan_profile(self.user_one, **profile)
        complete = self._scenario(self.user_one)
        incomplete = self._scenario(self.user_one, status="draft")
        original_updated_at = self.storage.get_plan_profile(self.user_one)["updated_at"]

        reordered = dict(profile)
        reordered["preferences"] = {
            "unavailable": [20272],
            "avoid_friday": True,
        }
        self.storage.save_plan_profile(self.user_one, **reordered)
        self.assertEqual(
            self.storage.get_plan_profile(self.user_one)["updated_at"],
            original_updated_at,
        )
        self.assertIsNone(
            self.storage.get_plan_scenario(complete, self.user_one)["stale_at"]
        )

        section_only = dict(profile)
        section_only["preferences"] = {
            **profile["preferences"],
            "avoid_early": True,
            "preferred_instructors": "Jane Professor",
        }
        self.storage.save_plan_profile(self.user_one, **section_only)
        self.assertTrue(
            self.storage.get_plan_profile(self.user_one)["preferences"]["avoid_early"]
        )
        self.assertIsNone(
            self.storage.get_plan_scenario(complete, self.user_one)["stale_at"]
        )

        changed = dict(profile)
        changed["max_units"] = 18
        self.storage.save_plan_profile(self.user_one, **changed)
        self.assertIsNotNone(
            self.storage.get_plan_scenario(complete, self.user_one)["stale_at"]
        )
        self.assertIsNone(
            self.storage.get_plan_scenario(incomplete, self.user_one)["stale_at"]
        )

    def test_offering_refresh_change_and_insert_stale_plans(self) -> None:
        offering = {
            "course_code": "ECON-351",
            "term_code": 20263,
            "season": "Fall",
            "year": 2026,
            "offered": True,
            "section_count": 2,
            "instructors": ["A Professor"],
            "schedules": ["MW 10:00-11:50"],
            "has_d_clearance": False,
            "units": "4",
            "source_url": "https://classes.usc.edu/term-20263/course/econ-351/",
            "import_complete": True,
        }
        self.storage.save_course_offering(**offering)
        complete_one = self._scenario(self.user_one)
        complete_two = self._scenario(self.user_two)
        old_capture = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        with self.storage._connect() as conn:
            conn.execute(
                """
                UPDATE course_offerings SET captured_at = ?
                WHERE course_code = 'ECON 351' AND term_code = 20263
                """,
                (old_capture,),
            )

        self.storage.save_course_offering(**offering)
        self.assertNotEqual(
            self.storage.get_course_offerings(["ECON 351"])[0]["captured_at"],
            old_capture,
        )
        self.assertIsNotNone(
            self.storage.get_plan_scenario(complete_one, self.user_one)["stale_at"]
        )
        self.assertIsNotNone(
            self.storage.get_plan_scenario(complete_two, self.user_two)["stale_at"]
        )

        complete_one = self._scenario(self.user_one)
        complete_two = self._scenario(self.user_two)
        changed = dict(offering)
        changed["section_count"] = 3
        self.storage.save_course_offering(**changed)
        self.assertIsNotNone(
            self.storage.get_plan_scenario(complete_one, self.user_one)["stale_at"]
        )
        self.assertIsNotNone(
            self.storage.get_plan_scenario(complete_two, self.user_two)["stale_at"]
        )

        after_change = self._scenario(self.user_one)
        inserted = dict(offering)
        inserted.update(course_code="MATH-125", section_count=1)
        self.storage.save_course_offering(**inserted)
        self.assertIsNotNone(
            self.storage.get_plan_scenario(after_change, self.user_one)["stale_at"]
        )


if __name__ == "__main__":
    unittest.main()
