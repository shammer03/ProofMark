"""A RapidRAW album per job: only ProofMark's own group is ever touched, and it follows the round."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from support import SheetDriver, make_roll, pm, pump

THEIRS = [{"type": "group", "id": "trips", "name": "Trips", "icon": None, "children": [
              {"type": "album", "id": "ice", "name": "Iceland", "icon": "star", "images": ["/x/a.nef", "/x/b.nef?vc=3f2a1c"]}]},
          {"type": "album", "id": "fav", "name": "Favourites", "icon": None, "images": ["/x/c.jpg"]}]


class AlbumFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.albums = pm.RR_ALBUMS
        self.albums.parent.mkdir(parents=True, exist_ok=True)
        for f in (self.albums, self.albums.with_name("albums.json.bak-before-proofmark")):
            f.unlink(missing_ok=True)
        self.job = Path(tempfile.mkdtemp()) / "Shoot"

    def read(self) -> list:
        return json.loads(self.albums.read_text())

    def ours(self) -> dict:
        group = next(x for x in self.read() if x.get("id") == pm.RR_GROUP_ID)
        self.assertEqual((group["type"], group["name"]), ("group", "ProofMark"))
        return group

    def test_creates_the_album_when_rapidraw_has_none(self) -> None:
        self.assertEqual(pm.sync_rapidraw_album(self.job, "Shoot", [Path("/p/1.tif"), Path("/p/2.tif")]), "")
        album = self.ours()["children"][0]
        self.assertEqual(album, {"type": "album", "id": pm.rr_album_id(self.job), "name": "Shoot", "icon": None,
                                 "images": ["/p/1.tif", "/p/2.tif"]})

    def test_your_albums_are_kept_and_backed_up(self) -> None:
        self.albums.write_text(json.dumps(THEIRS))
        pm.sync_rapidraw_album(self.job, "Shoot", [Path("/p/1.tif")])
        tree = self.read()
        self.assertEqual(tree[:2], THEIRS)
        self.assertEqual(json.loads(self.albums.with_name("albums.json.bak-before-proofmark").read_text()), THEIRS)

    def test_updates_in_place(self) -> None:
        pm.sync_rapidraw_album(self.job, "Shoot", [Path("/p/1.tif"), Path("/p/2.tif")])
        pm.sync_rapidraw_album(self.job, "Shoot (final)", [Path("/p/2.tif")])
        children = self.ours()["children"]
        self.assertEqual(len(children), 1)
        self.assertEqual((children[0]["name"], children[0]["images"]), ("Shoot (final)", ["/p/2.tif"]))
        other = Path(tempfile.mkdtemp()) / "Other"
        pm.sync_rapidraw_album(other, "Other", [Path("/p/9.tif")])
        self.assertEqual(len(self.ours()["children"]), 2)

    def test_unreadable_file_is_left_alone(self) -> None:
        self.albums.write_text("{ not json")
        self.assertIn("left alone", pm.sync_rapidraw_album(self.job, "Shoot", [Path("/p/1.tif")]))
        self.assertEqual(self.albums.read_text(), "{ not json")


class JobAlbumTest(unittest.TestCase):
    def setUp(self) -> None:
        pm.RR_ALBUMS.unlink(missing_ok=True)
        base = Path(tempfile.mkdtemp())
        self.roll = make_roll(base / "2026-080_Test", count=5, extras=False)
        for n in range(1, 6):
            pm.atomic_write_json(pm.pm_sidecar_path(self.roll / f"img_{n:02d}.jpg"), {"marks": [], "user_rating": 1})
        self.job = base / "Jobs" / "Shoot"
        self.job.mkdir(parents=True)
        pm.atomic_write_json(self.job / pm.JOB_FILE, {"title": "Shoot", "rule": "rated", "rolls": [str(self.roll)]})
        self.d = SheetDriver(self.roll)
        self.win = self.d.win
        self.page = self.win.open_job(self.job)
        self.d.wait_loaded(self.page)
        pump(100)

    def tearDown(self) -> None:
        self.d.close()

    def album_images(self) -> list:
        group = next(x for x in json.loads(pm.RR_ALBUMS.read_text()) if x.get("id") == pm.RR_GROUP_ID)
        return next(a for a in group["children"] if a["id"] == pm.rr_album_id(self.job))["images"]

    def test_button_sends_the_photos_on_the_sheet(self) -> None:
        self.page.album_button.click()
        self.assertEqual(sorted(Path(p).name for p in self.album_images()), [f"img_{n:02d}.jpg" for n in range(1, 6)])
        self.assertTrue(all(Path(p).is_absolute() and Path(p).parent == self.roll for p in self.album_images()))

    def test_next_round_updates_the_album(self) -> None:
        c = self.page.canvas
        for i in c.order[:2]:
            c.hover_index = i
            c.keep_frame()
        self.win.next_round()
        self.assertEqual(c.round, 2)
        self.assertEqual(len(self.album_images()), 2)


if __name__ == "__main__":
    unittest.main()
