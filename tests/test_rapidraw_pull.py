"""Stars changed in RapidRAW come back to ProofMark, without ever undoing a change made in ProofMark."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from support import SheetDriver, make_roll, pm


class PullTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = make_roll(Path(tempfile.mkdtemp()) / "roll", count=3, extras=False)
        self.d = SheetDriver(self.dir)
        self.d.win.cfg.set_setting("sync_mode", "manual")  # the tests write sidecars themselves, in order
        self.page = self.d.page
        self.fr = self.page.roll.frames[0]

    def tearDown(self) -> None:
        self.d.close()

    def sync(self) -> None:
        """Write the changed frames' sidecars now, the way the background sync does."""
        writer = pm.RapidSyncWorker()
        for i in sorted(self.page._sync_dirty):
            writer._process(self.page.build_job(i))
        self.page._sync_dirty.clear()

    def rr(self) -> dict:
        return json.loads(pm.rr_sidecar_path(self.fr.path).read_text())

    def set_in_rapidraw(self, rating: int) -> None:
        data = self.rr()
        data["rating"] = rating
        pm.rr_sidecar_path(self.fr.path).write_text(json.dumps(data))

    def rate_here(self, rating: int) -> None:
        self.fr.user_rating = rating
        self.page._sync_dirty.add(0)
        self.sync()

    def test_change_in_rapidraw_comes_back(self) -> None:
        self.rate_here(2)
        self.set_in_rapidraw(4)
        self.assertEqual(self.page.pull_rapidraw(), 1)
        self.assertEqual(self.fr.rating, 4)

    def test_after_taking_it_a_change_here_still_reaches_rapidraw(self) -> None:
        self.rate_here(2)
        self.set_in_rapidraw(4)
        self.page.pull_rapidraw()
        self.sync()
        self.rate_here(5)
        self.assertEqual(self.rr()["rating"], 5)
        self.assertEqual(self.page.pull_rapidraw(), 0)
        self.assertEqual(self.fr.rating, 5)

    def test_unsynced_change_here_is_not_undone(self) -> None:
        self.rate_here(2)
        self.fr.user_rating = 3  # changed here, not synced yet
        self.page._sync_dirty.add(0)
        self.assertEqual(self.page.pull_rapidraw(), 0)
        self.assertEqual(self.fr.rating, 3)

    def test_nothing_changed_nothing_taken(self) -> None:
        self.rate_here(3)
        self.assertEqual(self.page.pull_rapidraw(), 0)

    def test_rejected_frames_are_left_alone(self) -> None:
        self.rate_here(2)
        self.fr.marks.append(pm.Mark(pm.T_REJECT, [[0.1, 0.1], [0.9, 0.9]], 1))
        self.set_in_rapidraw(4)
        self.assertIsNone(pm.rapidraw_rating_change(self.fr))

    def test_rapidraw_edits_survive(self) -> None:
        self.rate_here(2)
        data = self.rr()
        data["adjustments"] = {"exposure": 0.4}
        data["rating"] = 3
        pm.rr_sidecar_path(self.fr.path).write_text(json.dumps(data))
        self.page.pull_rapidraw()
        self.sync()
        self.assertEqual(self.rr()["adjustments"], {"exposure": 0.4})
        self.assertEqual(self.rr()["rating"], 3)


if __name__ == "__main__":
    unittest.main()
