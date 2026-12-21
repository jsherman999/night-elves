from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from test_elves import Base
from elves import db, site_soak, web


class BrowserSoak(Base):
    def setUp(self):
        super().setUp()
        self.cfg["push"].update(github_app=True, prompt_targets=True, owners=["alice"])
        self.cfg["github"]["owner"] = "alice"
        self.cfg["jobs"]["night_elves_soak"] = "alice/night-elves-soak@main"
        self.at = datetime(2026, 12, 22, 1).astimezone()

    def test_separate_controller_has_one_slot_per_date_and_respects_skip(self):
        before = self.at - timedelta(hours=8)
        for _ in range(2):
            site_soak.schedule(self.conn, self.cfg, before)
        t = db.get(self.conn, 1)
        self.assertEqual((t["tier"], t["source"], t["run_after"]), ("job", db.UI_SOAK, db.iso(self.at)))
        self.assertIn("alice/night-elves-soak@main", t["prompt"])
        self.assertIsNone(db.next_task(self.conn, now=db.iso(self.at)))
        db.cancel(self.conn, 1)
        site_soak.tick(self.cfg, self.conn, None, self.at)
        self.assertEqual(db.get(self.conn, 1)["status"], "cancelled")
        self.assertEqual(len(db.list_tasks(self.conn)), 2)
        self.assertEqual(db.get(self.conn, 2)["run_after"], db.iso(self.at + timedelta(days=1)))

    def test_running_parent_survives_worker_recovery_and_finishes(self):
        def visit(cfg, conn, tid, cookie, step):
            db.requeue_stale(conn)
            self.assertEqual(db.get(conn, tid)["status"], "running")
            child = db.add_task(conn, "Test", override_hours=True)
            self.assertEqual(db.next_task(conn)["id"], child)
            step("Browser tested")
        with patch.object(site_soak, "exercise", side_effect=visit):
            site_soak.tick(self.cfg, self.conn, None, self.at)
        parent = db.get(self.conn, 1)
        self.assertEqual(parent["status"], "done")
        self.assertIn("Browser tested", Path(parent["result_path"]).read_text())

    def test_failed_soak_reports_once_and_keeps_tomorrow(self):
        with patch.object(site_soak, "exercise", side_effect=RuntimeError("test failure")) as run:
            for _ in range(2):
                site_soak.tick(self.cfg, self.conn, None, self.at)
            run.assert_called_once()
        self.assertEqual(db.get(self.conn, 1)["last_error"], "test failure")
        self.assertEqual(db.get(self.conn, 2)["status"], "queued")

    def test_disposable_destination_is_fixed(self):
        self.cfg["jobs"]["night_elves_soak"] = "alice/production@main"
        with self.assertRaises(ValueError):
            site_soak.schedule(self.conn, self.cfg, self.at)
        self.assertFalse(db.list_tasks(self.conn))
