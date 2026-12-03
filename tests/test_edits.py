"""Your RapidRAW edits on the sheet (RapidRAW's own preview, else an export), and K as a toggle."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from support import SheetDriver, make_roll, pm, pump

ADJ = {"exposure": 0.35, "contrast": 12, "curves": {"luma": [{"x": 0, "y": 0}, {"x": 255, "y": 255}]},
       "tiny": 1e-07, "enabled": True, "name": "Ektar look"}


class RecipeTest(unittest.TestCase):
    def test_render_key_matches_rapidraw(self) -> None:
        self.assertEqual(pm.rr_render_key({}), "RenderOptions { tonemapper_override: None, non_raw_tonemapper_override: "
                         "None, baseline: BaselineOptions { baseline_exposure: Some(0.7), "
                         "compensate_highlight_preservation: true } }Some(false)")
        key = pm.rr_render_key({"enableBaselineExposure": False, "tonemapperOverrideEnabled": True})
        self.assertIn("tonemapper_override: Some(0), non_raw_tonemapper_override: Some(0)", key)
        self.assertIn("baseline_exposure: None", key)

    def test_serde_style_json(self) -> None:
        self.assertEqual(pm._serde_json({"b": 1.0, "a": [1e-07, 0.5, None, "é"]}), '{"a":[1e-7,0.5,null,"é"],"b":1.0}')

    def test_unedited_photos_have_no_edit(self) -> None:
        d = Path(tempfile.mkdtemp())
        img = d / "a.tif"
        Image.new("RGB", (40, 30)).save(img)
        self.assertIsNone(pm.rapidraw_edits(img))
        pm.rr_sidecar_path(img).write_text(json.dumps({"adjustments": None}))
        self.assertIsNone(pm.rapidraw_edits(img))
        pm.rr_sidecar_path(img).write_text(json.dumps({"adjustments": {"baselineExposure": True}}))
        self.assertIsNone(pm.rapidraw_edits(img))


@unittest.skipIf(pm._blake3 is None, "blake3 not installed")
class EditsOnSheetTest(unittest.TestCase):
    def setUp(self) -> None:
        base = Path(tempfile.mkdtemp())
        self.dir = make_roll(base / "roll", count=3, extras=False)
        self.cache = base / "rr-cache"
        self.cache.mkdir()
        self.exports = base / "exports"
        self.exports.mkdir()
        self.patch = mock.patch.object(pm, "RR_THUMBS", self.cache)
        self.patch.start()
        self.img = self.dir / "img_01.jpg"
        pm.rr_sidecar_path(self.img).write_text(json.dumps({"version": 1, "rating": 0, "adjustments": ADJ}))
        self.originals = {p.name: p.read_bytes() for p in self.dir.glob("*.jpg")}

    def tearDown(self) -> None:
        self.patch.stop()
        self.assertEqual({p.name: p.read_bytes() for p in self.dir.glob("*.jpg")}, self.originals)

    def rapidraw_preview(self) -> Path:
        """What RapidRAW would write, named the way RapidRAW names it."""
        import blake3
        h = blake3.blake3()
        h.update(str(self.img).encode())
        h.update(int(self.img.stat().st_mtime).to_bytes(8, "little"))
        h.update(pm._serde_json(ADJ).encode())
        h.update(pm.rr_render_key({}).encode())
        out = self.cache / f"{h.hexdigest()}_medium.jpg"
        Image.new("RGB", (128, 85), (255, 0, 0)).save(out)
        return out

    def open(self) -> SheetDriver:
        with mock.patch.object(pm, "RR_SETTINGS", self.cache / "none.json"):
            d = SheetDriver(self.dir)
            d.wait_loaded()
            pump(200)
        return d

    def test_rapidraw_preview_is_found_and_shown(self) -> None:
        cached = self.rapidraw_preview()
        self.assertEqual(pm.rapidraw_cached_preview(self.img, {}), cached)
        d = self.open()
        fr = d.page.roll.frames[0]
        self.assertEqual((fr.edit_source, fr.edit_path), ("rapidraw", cached))
        self.assertGreater(fr.preview.pixelColor(10, 10).red(), 245)
        d.win.edits_action.setChecked(False)  # back to the plain scan
        self.assertLess(fr.preview.pixelColor(10, 10).red(), 245)
        d.win.edits_action.setChecked(True)
        d.canvas.viewport().repaint()
        d.close()

    def test_a_new_edit_changes_the_name_so_old_previews_are_never_shown(self) -> None:
        self.rapidraw_preview()
        changed = dict(ADJ, exposure=0.9)
        pm.rr_sidecar_path(self.img).write_text(json.dumps({"adjustments": changed}))
        self.assertIsNone(pm.rapidraw_cached_preview(self.img, {}))

    def test_export_is_the_fallback(self) -> None:
        Image.new("RGB", (120, 80), (0, 0, 255)).save(self.exports / "img_01.jpg")
        source, found = pm.find_edit(self.img, pm.exported_edits_index(str(self.exports)), {})
        self.assertEqual((source, found), ("export", self.exports / "img_01.jpg"))
        self.rapidraw_preview()
        self.assertEqual(pm.find_edit(self.img, pm.exported_edits_index(str(self.exports)), {})[0], "rapidraw")

    def test_export_shown_on_the_sheet(self) -> None:
        Image.new("RGB", (120, 80), (0, 0, 255)).save(self.exports / "img_02.jpg")
        cfg_patch = mock.patch.object(pm.ConfigStore, "setting",
                                      lambda self, k: str(self_exports) if k == "edits_folder" else orig(self, k))
        self_exports, orig = self.exports, pm.ConfigStore.setting
        with cfg_patch:
            d = self.open()
            fr = d.page.roll.frames[1]
            self.assertEqual(fr.edit_source, "export")
            d.close()


class KeepToggleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.d = SheetDriver(make_roll(Path(tempfile.mkdtemp()) / "roll", count=3, extras=False))
        self.c = self.d.canvas
        self.c.hover_index, self.c._kbd_nav = 0, False

    def tearDown(self) -> None:
        self.d.close()

    def test_k_in_first_look_stars_and_unstars(self) -> None:
        self.assertTrue(self.c.rounds_on)
        self.assertEqual(self.c.round, 0)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 1)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 0)

    def test_k_toggles_outside_a_round(self) -> None:
        self.c.stop_rounds()
        self.c.frames[0].user_rating = 2
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 3)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 2)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 3)

    def test_k_after_rating_by_number_starts_from_there(self) -> None:
        self.c.stop_rounds()
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 1)
        self.c.set_rating(4)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 5)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 4)

    def test_k_never_lowers_a_photo_further_along_than_the_round(self) -> None:
        self.c.frames[0].user_rating = 4
        self.d.win.set_round(1)
        self.c.keep_frame()
        self.assertEqual(self.c.frames[0].rating, 4)


if __name__ == "__main__":
    unittest.main()
