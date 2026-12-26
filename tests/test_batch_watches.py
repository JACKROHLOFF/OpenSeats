"""Focused storage tests for atomic multi-section watch creation."""

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path

from usc_alarm.storage import (
    Storage,
    WatchBatchResult,
    WatchBatchSelection,
    WatchCapacityExceeded,
)
from usc_alarm.usc_api import SectionInfo


def make_section(
    section_id: str,
    *,
    course_code: str = "ECON-203",
    registered: int = 20,
    total: int = 30,
    cancelled: bool = False,
) -> SectionInfo:
    return SectionInfo(
        section_id=section_id,
        course_code=course_code,
        course_name=f"{course_code} title",
        registered_seats=registered,
        total_seats=total,
        is_cancelled=cancelled,
        is_full=registered >= total,
        link_code="A",
        section_type="Lecture",
        schedule_text="MW 10:00am-11:50am",
        units="4.0",
        instructors=["Ada Faculty"],
        has_d_clearance=False,
    )


class AtomicWatchBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.temp_dir.name) / "alarm.db")
        self.alice = self.storage.create_user("alice", "password123")
        self.bob = self.storage.create_user("bob", "password123")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def selection(
        self,
        section_id: str,
        *,
        course_code: str = "ECON-203",
        snapshot: SectionInfo | None = None,
    ) -> WatchBatchSelection:
        return WatchBatchSelection(
            term_code=20263,
            course_code=course_code,
            section_id=section_id,
            snapshot=snapshot,
        )

    def test_adds_unique_batch_and_seeds_section_snapshots(self) -> None:
        first = make_section("26028", registered=17, total=25)
        second = make_section(
            "26030",
            course_code="MATH-125",
            registered=25,
            total=25,
        )

        result = self.storage.add_watches_batch(
            self.alice.id,
            [
                self.selection("26028", snapshot=first),
                self.selection(
                    "26030", course_code="MATH-125", snapshot=second
                ),
            ],
            max_total=2,
        )

        self.assertIsInstance(result, WatchBatchResult)
        self.assertEqual(result.total_count, 2)
        self.assertEqual(result.added_count, 2)
        self.assertEqual(result.existing_count, 0)
        watches = {
            (watch.course_code, watch.section_id): watch
            for watch in self.storage.list_watches_for_user(self.alice.id)
        }
        econ = watches[("ECON-203", "26028")]
        self.assertEqual(econ.course_name, "ECON-203 title")
        self.assertEqual(econ.registered_seats, 17)
        self.assertEqual(econ.total_seats, 25)
        self.assertTrue(econ.is_open)
        self.assertIsNotNone(econ.last_checked)
        math = watches[("MATH-125", "26030")]
        self.assertFalse(math.is_open)

    def test_existing_and_request_duplicates_are_idempotent(self) -> None:
        existing_id = self.storage.add_watch(
            self.alice.id, 20263, "ECON-203", "26028"
        )
        duplicate = self.selection("26028", snapshot=make_section("26028"))
        new = self.selection("26030", snapshot=make_section("26030"))

        result = self.storage.add_watches_batch(
            self.alice.id, [duplicate, duplicate, new, new], max_total=2
        )

        self.assertEqual(result.total_count, 2)
        self.assertEqual(result.existing_watch_ids, (existing_id,))
        self.assertEqual(result.added_count, 1)
        self.assertEqual(len(self.storage.list_watches_for_user(self.alice.id)), 2)

        repeated = self.storage.add_watches_batch(
            self.alice.id, [duplicate, new], max_total=2
        )
        self.assertEqual(repeated.added_count, 0)
        self.assertEqual(repeated.existing_count, 2)
        self.assertEqual(repeated.watch_ids, result.watch_ids)

    def test_existing_shared_section_is_still_user_scoped(self) -> None:
        alice_id = self.storage.add_watch(
            self.alice.id, 20263, "ECON-203", "26028"
        )

        result = self.storage.add_watches_batch(
            self.bob.id, [self.selection("26028")], max_total=1
        )

        self.assertEqual(result.added_count, 1)
        self.assertNotEqual(result.watch_ids[0], alice_id)
        self.assertEqual(len(self.storage.list_watches_for_user(self.alice.id)), 1)
        self.assertEqual(len(self.storage.list_watches_for_user(self.bob.id)), 1)
        self.assertEqual(self.storage.count_tracked_sections(), 1)

    def test_capacity_failure_rolls_back_entire_batch(self) -> None:
        original_id = self.storage.add_watch(
            self.alice.id, 20263, "ECON-203", "26028"
        )

        with self.assertRaises(WatchCapacityExceeded) as caught:
            self.storage.add_watches_batch(
                self.alice.id,
                [
                    self.selection("26030", snapshot=make_section("26030")),
                    self.selection("26032", snapshot=make_section("26032")),
                ],
                max_total=2,
            )

        self.assertEqual(caught.exception.current_count, 1)
        self.assertEqual(caught.exception.requested_new, 2)
        self.assertEqual(caught.exception.max_total, 2)
        watches = self.storage.list_watches_for_user(self.alice.id)
        self.assertEqual([watch.id for watch in watches], [original_id])
        self.assertEqual(self.storage.count_tracked_sections(), 1)

    def test_concurrent_batches_cannot_race_past_capacity(self) -> None:
        barrier = Barrier(2)

        def submit(section_id: str) -> str:
            barrier.wait()
            try:
                self.storage.add_watches_batch(
                    self.alice.id,
                    [self.selection(section_id)],
                    max_total=1,
                )
            except WatchCapacityExceeded:
                return "full"
            return "added"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(submit, ("26028", "26030")))

        self.assertCountEqual(outcomes, ["added", "full"])
        self.assertEqual(len(self.storage.list_watches_for_user(self.alice.id)), 1)
        self.assertEqual(self.storage.count_tracked_sections(), 1)

    def test_validation_finishes_before_any_write(self) -> None:
        invalid_snapshot = make_section("different")
        with self.assertRaisesRegex(ValueError, "section_id does not match"):
            self.storage.add_watches_batch(
                self.alice.id,
                [
                    self.selection("26028", snapshot=make_section("26028")),
                    self.selection("26030", snapshot=invalid_snapshot),
                ],
            )

        self.assertEqual(self.storage.list_watches_for_user(self.alice.id), [])
        self.assertEqual(self.storage.count_tracked_sections(), 0)

    def test_rejects_more_than_32_before_writes(self) -> None:
        selections = [self.selection(str(26000 + i)) for i in range(33)]

        with self.assertRaisesRegex(ValueError, "at most 32"):
            self.storage.add_watches_batch(self.alice.id, selections)

        self.assertEqual(self.storage.list_watches_for_user(self.alice.id), [])
        self.assertEqual(self.storage.count_tracked_sections(), 0)

    def test_all_existing_is_allowed_when_account_is_now_over_cap(self) -> None:
        watch_id = self.storage.add_watch(
            self.alice.id, 20263, "ECON-203", "26028"
        )

        result = self.storage.add_watches_batch(
            self.alice.id, [self.selection("26028")], max_total=0
        )

        self.assertEqual(result.watch_ids, (watch_id,))
        self.assertEqual(result.added_count, 0)


if __name__ == "__main__":
    unittest.main()
