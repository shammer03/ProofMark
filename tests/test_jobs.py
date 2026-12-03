"""Jobs: the chosen frames of several rolls on one sheet, without copying a photo or confusing two rolls."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from support import SheetDriver, make_roll, pm, pump, snapshot


def star(fr: "pm.Frame", rating: int = 5) -> None:
    fr.user_rating = rating


def save_roll_info(folder: Path, **info) -> None:
    (folder / ".proofmark-roll.json").write_text(json.dumps({"version": 2, **info}), encoding="utf-8")


def rate_on_disk(image: Path, rating: int) -> None:
    pm.atomic_write_json(pm.pm_sidecar_path(image), {"version": 1, "marks": [], "user_rating": rating})


class JobTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp())
        self.r400 = make_roll(self.base / "2026-061_Ektacolor400", count=4, extras=False)
        self.r800 = make_roll(self.base / "2026-063_Ektacolor800", count=4, extras=False)
        save_roll_info(self.r400, film="Kodak Ektacolor 400", camera="Pentax LX", lens="50mm", lab="Reformed", push=1)
        save_roll_info(self.r800, film="Kodak Ektacolor 800", camera="Yashica", lens="45mm")
        rate_on_disk(self.r400 / "img_02.jpg", 4)
        rate_on_disk(self.r400 / "img_04.jpg", 2)
        rate_on_disk(self.r800 / "img_01.jpg", 5)
        rate_on_disk(self.r800 / "img_03.jpg", 3)
        self.originals = {**snapshot(self.r400), **{"800/" + k: v for k, v in snapshot(self.r800).items()}}
        self.jobs = self.base / "Jobs"
        self.job_dir = self.jobs / "Riverside Shoot"
        self.job_dir.mkdir(parents=True)
        pm.atomic_write_json(self.job_dir / pm.JOB_FILE, {
            "version": 1, "title": "Riverside Shoot", "rule": "rated",
            "rolls": [str(self.r400), str(self.r800)]})
        self.d = SheetDriver(self.r400)  # a window with the 400 roll open, like mid-cull
        self.win = self.d.win

    def tearDown(self) -> None:
        self.d.close()
        after = {**snapshot(self.r400), **{"800/" + k: v for k, v in snapshot(self.r800).items()}}
        self.assertEqual(after, self.originals, "a photo file changed")

    def open_job(self) -> "pm.JobPage":
        page = self.win.open_job(self.job_dir)
        self.d.wait_loaded(page)
        pump(100)
        return page

    def flush(self) -> None:
        for page in self.win.pages():
            page.flush_sync()
        self.win.sync_worker.stop()
        self.win.sync_worker.wait()

    # ── what the job shows ──────────────────────────────────────────────────
    def test_job_gathers_the_rated_frames_of_every_roll(self) -> None:
        page = self.open_job()
        names = [page.roll.frames[i].path.relative_to(self.base).as_posix() for i in page.roll.order]
        self.assertEqual(names, ["2026-061_Ektacolor400/img_02.jpg", "2026-061_Ektacolor400/img_04.jpg",
                                 "2026-063_Ektacolor800/img_01.jpg", "2026-063_Ektacolor800/img_03.jpg"])

    def test_each_frame_keeps_its_own_film_and_roll_number(self) -> None:
        page = self.open_job()
        job = page.roll
        films = [job.frame_film(i) for i in job.order]
        self.assertEqual(films, ["Kodak Ektacolor 400"] * 2 + ["Kodak Ektacolor 800"] * 2)
        self.assertEqual(job.label(job.order[0]), "061·" + pm.format_frame_number(2 + pm.NUMBERING["start"] - 1))
        self.assertTrue(job.label(job.order[2]).startswith("063·"))
        self.assertIn("Ektacolor 800", job.caption(job.order[2]))

    def test_three_star_rule(self) -> None:
        data = json.loads((self.job_dir / pm.JOB_FILE).read_text())
        data["rule"] = "3up"
        pm.atomic_write_json(self.job_dir / pm.JOB_FILE, data)
        page = self.open_job()
        self.assertEqual(sorted(page.roll.frames[i].name for i in page.roll.order), ["img_01.jpg", "img_02.jpg", "img_03.jpg"])

    # ── the risk: the same photo open in a roll tab and a job tab ───────────
    def test_job_and_roll_tab_share_one_frame(self) -> None:
        roll_page = self.d.page
        page = self.open_job()
        self.assertIs(page.roll.sources[str(self.r400.resolve())], roll_page.roll)
        fr_job = next(fr for fr in page.roll.frames if fr.path == self.r400 / "img_02.jpg")
        fr_roll = next(fr for fr in roll_page.roll.frames if fr.path == self.r400 / "img_02.jpg")
        self.assertIs(fr_job, fr_roll)
        fr_job.user_rating = 1
        self.assertEqual(fr_roll.rating, 1)

    def test_roll_opened_after_the_job_uses_the_jobs_frames(self) -> None:
        page = self.open_job()
        fr = next(f for f in page.roll.frames if f.path == self.r800 / "img_01.jpg")
        fr.user_rating = 2  # changed in the job, not synced yet
        roll_page = self.win.open_roll(self.r800)
        self.d.wait_loaded(roll_page)
        self.assertIs(roll_page.roll, page.roll.sources[str(self.r800.resolve())])
        self.assertEqual(next(f for f in roll_page.roll.frames if f.name == "img_01.jpg").rating, 2)

    def test_a_roll_never_opens_twice(self) -> None:
        n = self.win.tabs.count()
        again = self.win.open_roll(self.r400)
        self.assertIs(again, self.d.page)
        self.assertEqual(self.win.tabs.count(), n)
        self.open_job()
        self.win.open_roll(self.job_dir)  # Open Recent / drop of the job folder
        self.assertEqual(self.win.tabs.count(), n + 1)

    # ── the risk: the job writing the wrong film or roll into a photo's sidecars ──
    def test_sync_from_the_job_writes_each_photos_own_roll_data(self) -> None:
        page = self.open_job()
        for i in page.roll.order:
            page.roll.frames[i].label = "green"
            page._sync_dirty.add(i)
        self.flush()
        a = json.loads(pm.pm_sidecar_path(self.r400 / "img_02.jpg").read_text())
        b = json.loads(pm.pm_sidecar_path(self.r800 / "img_01.jpg").read_text())
        self.assertEqual((a["film"], a["camera"], a["lens"], a["label"]), ("Kodak Ektacolor 400", "Pentax LX", "50mm", "green"))
        self.assertEqual((b["film"], b["camera"], b["lens"]), ("Kodak Ektacolor 800", "Yashica", "45mm"))
        xmp = (self.r400 / "img_02.xmp").read_text()
        self.assertIn("Reformed", xmp)
        self.assertNotIn("Riverside Shoot", xmp)  # the job's name never goes into a photo

    def test_the_job_writes_nothing_in_the_roll_folders_but_sidecars(self) -> None:
        before = {p.name for p in self.r800.iterdir()}
        roll_json = (self.r400 / ".proofmark-roll.json").read_text()
        page = self.open_job()
        page.canvas.reverse_order()
        page.roll.save_info()
        self.assertEqual({p.name for p in self.r800.iterdir()}, before)
        self.assertEqual((self.r400 / ".proofmark-roll.json").read_text(), roll_json)
        self.assertEqual([p.name for p in self.job_dir.iterdir()], [pm.JOB_FILE])

    # ── order, refresh, session ─────────────────────────────────────────────
    def test_order_is_kept_by_the_job(self) -> None:
        page = self.open_job()
        page.canvas.reverse_order()
        order = [page.roll.key(i) for i in page.roll.order]
        self.win.close_tab(self.win.tabs.indexOf(page))
        page = self.open_job()
        self.assertEqual([page.roll.key(i) for i in page.roll.order], order)

    def test_refresh_adds_new_stars_and_keeps_demoted_frames(self) -> None:
        page = self.open_job()
        roll = self.d.page.roll
        next(f for f in roll.frames if f.name == "img_01.jpg").user_rating = 3   # starred on the roll tab
        next(f for f in roll.frames if f.name == "img_02.jpg").user_rating = 0   # un-starred mid-cull
        self.assertEqual(page.refresh_frames(), 1)
        names = {page.roll.frames[i].path.relative_to(self.base).as_posix() for i in page.roll.order}
        self.assertIn("2026-061_Ektacolor400/img_01.jpg", names)
        self.assertIn("2026-061_Ektacolor400/img_02.jpg", names)

    def test_session_restores_the_job(self) -> None:
        page = self.open_job()
        self.win.save_session()
        state = json.loads(pm.SESSION_FILE.read_text())
        self.assertIn({"job": str(self.job_dir)}, [{"job": r.get("job")} for r in state["rolls"] if r.get("job")])
        self.win.close_tab(self.win.tabs.indexOf(page))
        self.win.close_tab(self.win.tabs.indexOf(self.d.page))
        self.win.offer_session_restore()
        self.win.restore_session()
        self.d.wait_loaded(self.win.pages()[-1])
        self.assertEqual([type(p).__name__ for p in self.win.pages()], ["RollPage", "JobPage"])
        job = self.win.pages()[1]
        self.assertIs(job.roll.sources[str(self.r400.resolve())], self.win.pages()[0].roll)

    def test_missing_roll_is_reported_not_fatal(self) -> None:
        data = json.loads((self.job_dir / pm.JOB_FILE).read_text())
        data["rolls"].append(str(self.base / "unplugged-drive" / "2026-099"))
        pm.atomic_write_json(self.job_dir / pm.JOB_FILE, data)
        page = self.open_job()
        self.assertEqual(len(page.roll.missing), 1)
        self.assertEqual(len(page.roll.frames), 4)
        self.assertIn("not found", page.info.text())

    def test_compare_across_rolls(self) -> None:
        page = self.open_job()
        c = page.canvas
        a, b = page.roll.order[0], page.roll.order[2]
        c.hover_index = a
        c.toggle_compare(True)
        c.hover_index = b
        c.viewport().repaint()
        self.assertTrue(c.compare)
        self.assertEqual(page.roll.frame_film(c.compare_a), "Kodak Ektacolor 400")
        self.assertEqual(page.roll.frame_film(c.hover_index), "Kodak Ektacolor 800")

    def test_print_and_export_use_each_frames_film(self) -> None:
        page = self.open_job()
        job = self.win._sheet_job(page)
        metas = {job.meta_for(i)["edge"] for i in page.roll.order}
        self.assertEqual(len(metas), 2)

    # ── New Job window ──────────────────────────────────────────────────────
    def test_new_job_dialog_counts_and_refuses_inside_a_roll(self) -> None:
        dlg = pm.NewJobDialog(self.win)
        dlg._add_roll(self.r800)
        dlg.name.setText("Client Shoot")
        dlg.where.setText(str(self.jobs))
        self.assertTrue(dlg.ok.isEnabled())
        self.assertIn("4 frame(s) from 2 roll(s)", dlg.count.text())
        dlg.where.setText(str(self.r400))
        self.assertFalse(dlg.ok.isEnabled())
        dlg.where.setText(str(self.jobs))
        dlg._create()
        self.assertTrue(pm.is_job_folder(self.jobs / "Client Shoot"))
        dlg.deleteLater()

    def test_group_similar_puts_look_alikes_together(self) -> None:
        h = {0: 0b0, 1: (1 << 63) - 1, 2: 0b111, 3: ((1 << 63) - 1) ^ 0b11}
        self.assertEqual(pm.similar_groups([0, 1, 2, 3], h), [[0, 2], [1, 3]])
        page = self.open_job()
        page.canvas.group_similar()
        self.assertEqual(sorted(page.roll.order), list(range(len(page.roll.frames))))


if __name__ == "__main__":
    unittest.main()
