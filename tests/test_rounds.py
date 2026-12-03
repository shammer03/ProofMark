"""Star rounds (review N-star photos, K keeps the best), the Group Similar toggle and the New Job button."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from support import SheetDriver, make_roll, pm, pump


class RoundTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = make_roll(Path(tempfile.mkdtemp()) / "2026-070_Test", count=8, extras=False)
        self.d = SheetDriver(self.dir)
        self.c = self.d.canvas
        self.win = self.d.win
        for n, fr in enumerate(self.c.frames):  # frames 0-5 have one star, 6-7 none
            fr.user_rating = 1 if n < 6 else 0

    def tearDown(self) -> None:
        self.d.close()

    def look_at(self, i: int) -> None:
        self.c.hover_index = i
        for _ in range(3):
            self.c._review_tick()

    def test_round_shows_only_that_star_level_and_up(self) -> None:
        self.win.set_round(1)
        self.c._refresh_order()
        self.assertEqual(self.c.round, 1)
        self.assertEqual(sorted(self.c.order), [0, 1, 2, 3, 4, 5])
        self.assertFalse(self.win.filter_combo.isEnabled())

    def test_k_keeps_for_the_next_round_and_k_again_undoes(self) -> None:
        self.win.set_round(1)
        self.c.hover_index, self.c._kbd_nav = 2, False
        self.c.keep_frame()
        self.assertEqual(self.c.frames[2].rating, 2)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[2].rating, 1)
        self.c.keep_frame()
        self.c.undo()
        self.assertEqual(self.c.frames[2].rating, 1)

    def test_kept_photos_stay_on_the_sheet(self) -> None:
        self.win.set_round(1)
        self.c.hover_index = 0
        self.c.keep_frame()
        self.c.frames[1].user_rating = 0  # dropped below the round: still shown until the round changes
        self.c._refresh_order()
        self.assertIn(0, self.c.order)
        self.assertIn(1, self.c.order)

    def test_next_round_waits_for_every_photo_and_for_the_click(self) -> None:
        self.win.set_round(1)
        for i in range(5):
            self.look_at(i)
        self.c.hover_index = 0
        self.c.keep_frame()
        self.win._update_round_ui()
        self.assertIn("1 not looked at yet", self.win.round_label.text())
        self.assertEqual(self.c.round, 1, "never moves on by itself")
        self.look_at(5)
        self.win._update_round_ui()
        self.assertIn("click Next Round", self.win.round_label.text())
        self.assertIn("background", self.win.next_round_button.styleSheet())
        self.assertEqual(self.c.round, 1, "the next round must never start by itself")
        self.win.next_round_action.trigger()
        self.assertEqual(self.c.round, 2)
        self.c._refresh_order()
        self.assertEqual(self.c.order, [0])

    def test_next_round_works_whenever_you_click_it(self) -> None:
        self.win.set_round(1)
        self.c.hover_index = 0
        self.c.keep_frame()  # nothing looked at in this session: your call still goes through
        self.win.next_round_action.trigger()
        self.assertEqual(self.c.round, 2)

    def test_frame_count_follows_the_round(self) -> None:
        self.win.set_round(1)
        self.assertIn("6 of 8 frames", self.d.page.info.text())
        self.c.hover_index = 0
        self.c.keep_frame()
        self.c.hover_index = 1
        self.c.keep_frame()
        self.win.next_round_action.trigger()
        self.assertEqual(self.c.round, 2)
        self.assertIn("2 of 8 frames", self.d.page.info.text())
        self.assertIn("Round 2: 2 photos", self.win.round_label.text())

    def test_a_quick_pass_over_a_frame_is_not_a_review(self) -> None:
        self.win.set_round(1)
        self.c.hover_index = 3
        self.c._review_tick()
        self.c.hover_index = 4
        self.c._review_tick()
        self.assertEqual(self.c.reviewed, set())

    def test_compare_counts_both_photos_as_reviewed(self) -> None:
        self.win.set_round(1)
        self.c.hover_index = 1
        self.c.toggle_compare(True)
        self.c.hover_index = 4
        for _ in range(3):
            self.c._review_tick()
        self.assertEqual(self.c.reviewed, {1, 4})

    def test_round_survives_reopening_the_roll(self) -> None:
        self.win.set_round(1)
        self.look_at(0)
        self.c._save_round()
        self.win.close_tab(self.win.tabs.indexOf(self.d.page))
        page = self.win.open_roll(self.dir)
        self.d.wait_loaded(page)
        self.assertEqual(page.canvas.round, 1)
        self.assertEqual(len(page.canvas.round_members), 6)
        self.assertEqual(page.canvas.reviewed, {0})

    def test_clicking_the_lit_star_shows_every_frame(self) -> None:
        self.win.set_round(2)
        self.win.set_round(2)
        self.assertFalse(self.c.rounds_on)
        self.assertTrue(self.win.filter_combo.isEnabled())
        self.c._refresh_order()
        self.assertEqual(len(self.c.order), 8)

    def test_round_frames_paint(self) -> None:
        self.win.set_round(1)
        self.c.hover_index = 0
        self.c.keep_frame()
        self.c.viewport().repaint()
        pump()


class GroupToggleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = make_roll(Path(tempfile.mkdtemp()) / "roll", count=6, extras=False)
        self.d = SheetDriver(self.dir)
        self.c = self.d.canvas

    def tearDown(self) -> None:
        self.d.close()

    def test_group_then_ungroup_restores_the_order(self) -> None:
        before = list(self.c.roll.order)
        pm.similar_groups, real = (lambda order, h, limit=16: [[order[0], order[3]], [order[1]], [order[2]],
                                                              [order[4]], [order[5]]]), pm.similar_groups
        try:
            self.d.win.group_action.trigger()
        finally:
            pm.similar_groups = real
        self.assertTrue(self.c.grouped)
        self.assertTrue(self.d.win.group_action.isChecked())
        self.assertEqual(self.c.roll.order[:2], [before[0], before[3]])
        self.c.frames[3].user_rating = 4  # stars given while grouped stay
        self.d.win.group_action.trigger()
        self.assertFalse(self.c.grouped)
        self.assertFalse(self.d.win.group_action.isChecked())
        self.assertEqual(self.c.roll.order, before)
        self.assertEqual(self.c.frames[3].rating, 4)
        info = json.loads((self.dir / ".proofmark-roll.json").read_text())
        self.assertIsNone(info.get("ungrouped"))

    def test_grouping_is_remembered(self) -> None:
        pm.similar_groups, real = (lambda order, h, limit=16: [[order[0], order[2]]] + [[i] for i in order if i not in
                                                              (order[0], order[2])]), pm.similar_groups
        try:
            self.c.toggle_group()
        finally:
            pm.similar_groups = real
        info = json.loads((self.dir / ".proofmark-roll.json").read_text())
        self.assertIsInstance(info.get("ungrouped"), list)
        self.assertTrue(pm.Roll(self.dir, "", "", "").ungrouped)

    def test_no_look_alikes_leaves_the_toggle_off(self) -> None:
        pm.similar_groups, real = (lambda order, h, limit=16: [[i] for i in order]), pm.similar_groups
        try:
            self.d.win.group_action.trigger()
        finally:
            pm.similar_groups = real
        self.assertFalse(self.c.grouped)
        self.assertFalse(self.d.win.group_action.isChecked())


class StartingRoundsTest(unittest.TestCase):
    """A sheet is in a round by itself: the lowest star level on it, or First look with no stars."""

    def setUp(self) -> None:
        self.dir = make_roll(Path(tempfile.mkdtemp()) / "2026-071_Test", count=5, extras=False)

    def open(self) -> None:
        self.d = SheetDriver(self.dir)
        self.c, self.win = self.d.canvas, self.d.win

    def tearDown(self) -> None:
        self.d.close()

    def star_on_disk(self, ratings: dict[int, int]) -> None:
        for n, r in ratings.items():
            pm.atomic_write_json(pm.pm_sidecar_path(self.dir / f"img_{n:02d}.jpg"), {"marks": [], "user_rating": r})

    def test_starred_sheet_opens_in_the_lowest_stars_round(self) -> None:
        self.star_on_disk({1: 3, 2: 2, 4: 5})
        self.open()
        self.assertTrue(self.c.rounds_on)
        self.assertEqual(self.c.round, 2)
        self.win._update_round_ui()
        self.assertTrue(self.win.round_actions[2].isChecked())
        self.assertIn("Round 2", self.win.round_label.text())
        self.c._refresh_order()
        self.assertEqual(len(self.c.order), 3)
        self.assertFalse((self.dir / ".proofmark-roll.json").exists(), "opening alone writes nothing")

    def test_unstarred_roll_opens_in_first_look_with_every_photo(self) -> None:
        self.open()
        self.assertEqual((self.c.rounds_on, self.c.round), (True, 0))
        self.c._refresh_order()
        self.assertEqual(len(self.c.order), 5)
        self.win._update_round_ui()
        self.assertIn("First look", self.win.round_label.text())
        self.c.hover_index = 0
        self.c.keep_frame()  # starring in the first pass
        for i in range(5):
            self.c.hover_index = i
            for _ in range(3):
                self.c._review_tick()
        self.win._update_round_ui()
        self.assertTrue(self.win.next_round_action.isEnabled())
        self.assertEqual(self.c.round, 0, "never moves on by itself")
        self.win.next_round_action.trigger()
        self.assertEqual(self.c.round, 1)

    def test_rounds_off_is_remembered_until_a_star_is_clicked(self) -> None:
        self.star_on_disk({1: 1})
        self.open()
        self.win.set_round(1)  # the lit star: off
        self.assertFalse(self.c.rounds_on)
        self.win.close_tab(self.win.tabs.indexOf(self.d.page))
        page = self.win.open_roll(self.dir)
        self.d.wait_loaded(page)
        self.assertFalse(page.canvas.rounds_on)
        self.win.set_round(1)
        self.assertTrue(page.canvas.rounds_on)

    def test_enlarge_and_arrow_through_a_job_round(self) -> None:
        self.star_on_disk({n: 1 for n in range(1, 6)})
        self.open()
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        jobs = self.dir.parent / "Jobs" / "Shoot"
        jobs.mkdir(parents=True)
        pm.atomic_write_json(jobs / pm.JOB_FILE, {"title": "Shoot", "rule": "rated", "rolls": [str(self.dir)]})
        page = self.win.open_job(jobs)
        self.d.wait_loaded(page)
        pump(150)
        c = page.canvas
        self.assertEqual((c.rounds_on, c.round), (True, 1), "a job of starred frames is in round 1 by itself")
        self.d.canvas, self.d.vp = c, c.viewport()
        self.d.click(self.d.point(c.order[0]))
        pump(700)
        for _ in range(len(c.order)):
            QTest.keyClick(c, Qt.Key_Right)
            pump(700)
        self.assertEqual(c.reviewed, c.round_members)
        self.assertTrue(self.win.next_round_action.isEnabled())
        self.assertIn("click Next Round", self.win.round_label.text())
        saved = json.loads((jobs / pm.JOB_FILE).read_text())["round"]
        self.assertEqual(saved["level"], 1)


class WelcomeTest(unittest.TestCase):
    def test_toolbars_fit_a_1280_wide_window(self) -> None:
        win = pm.MainWindow(pm.ConfigStore())
        win.cfg.set_setting("menu_mode", "compact")
        win.apply_settings()
        win.resize(1280, 690)
        win.show()
        pump(100)
        for bar in (win.tool_bar, win.brush_bar):
            ext = [w for w in bar.findChildren(pm.QToolButton) if w.objectName() == "qt_toolbar_ext_button"]
            self.assertFalse(any(w.isVisible() for w in ext), f"{bar.windowTitle()} toolbar overflows")
        win.close()
        win.deleteLater()

    def test_new_job_button_sits_under_import_and_matches_it(self) -> None:
        win = pm.MainWindow(pm.ConfigStore())
        w = win.welcome
        self.assertEqual(w.job_btn.objectName(), w.import_btn.objectName())
        self.assertIn("New Job", w.job_btn.text())
        win.close()
        win.deleteLater()


if __name__ == "__main__":
    unittest.main()
