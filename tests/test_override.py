"""Manual scheduling uses an isolated queue and simulated backends."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import sqlite3
from pathlib import Path
from unittest.mock import patch

from elves import cli, config, db, pages, verify, web
from elves.dispatcher import Night
from test_elves import Base, Fake


class OverrideTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["backends"]["claude_agent"] = dict(type="command", window=[1, 7], max_runs_per_night=2)
        self.cfg["roles"].update(classifier="local", local_agent="", agent="claude_agent", frontier_api="")
        self.now = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=12)
        self.models = {"local": Fake("AGENT"), "claude_cli": Fake("search result"),
                       "claude_agent": Fake("STATUS: DONE\nCHECK: test -d .")}
        self.worker = Night(self.cfg, self.conn, self.models, now_fn=lambda: self.now, log=lambda *_: None)

    def test_auto_runs_at_noon_once_ahead_of_other_due_work(self):
        ordinary = db.add_task(self.conn, "normal", run_after=db.iso(), priority=1)
        tid = db.add_task(self.conn, "build something", priority=2, override_hours=True)
        self.assertEqual(db.next_task(self.conn, due_only=True)["id"], tid)
        with patch.object(verify, "run_check", return_value=(0, "")):
            stats = self.worker.run(due_only=True)
        self.assertEqual((stats["done"], stats["skipped"]), (1, 1))
        task = db.get(self.conn, tid)
        self.assertEqual((task["needs"], task["backend"], task["override_hours"]), ("agent", "claude_agent", 0))
        self.assertEqual(len(self.models["claude_agent"].calls), 1)
        self.assertEqual(db.get(self.conn, ordinary)["status"], "queued")
        self.assertEqual(db.get(self.conn, ordinary)["needs"], "agent")
        db.requeue(self.conn, tid)
        self.assertIsNone(self.worker.route(db.get(self.conn, tid)))

    def test_single_run_now_button_overrides_hours_for_promoted_auto(self):
        tid = db.add_task(self.conn, "write code", priority=1)
        def act(action):
            web.act(self.cfg, self.conn, tid, {"action": action})
            return db.get(self.conn, tid)
        db.change(self.conn, tid, run_after=db.iso())
        waiting = self.worker.size_up(db.get(self.conn, tid))
        self.assertIsNone(self.worker.route(waiting))
        self.assertIn("01:00", web.agent_window_notice(self.cfg, waiting, self.now))
        self.assertIn("Run now", pages.task(waiting, None))
        self.assertNotIn("Override hours and run", pages.task(waiting, None))
        self.assertNotIn("Override hours and run", pages.task(waiting, None, readonly=True))
        active = act("now")
        self.assertEqual(self.worker.route(active).executor, "claude_agent")
        self.assertIn("Run now requested", pages.task(active, None))
        self.assertFalse(web.agent_window_notice(self.cfg, active, self.now))
        self.assertIsNotNone(self.worker.route(act("now")))
        act("override_hours")
        db.change(self.conn, tid, prompt="write better code", tier="agent")
        self.assertTrue(db.can_override(db.get(self.conn, tid)))
        self.assertIsNone(self.worker.route(db.get(self.conn, tid)))

    def test_web_search_uses_cli_without_lifting_limits(self):
        self.models["local"] = Fake("WEB")
        tid = db.add_task(self.conn, "look up a fact", override_hours=True)
        t = self.worker.size_up(db.get(self.conn, tid))
        self.assertEqual(self.worker.route(t).executor, "claude_cli")
        self.worker.down.add("claude_cli")
        self.assertIsNone(self.worker.route(t))
        self.worker.down.clear()
        for _ in range(2):
            db.record_spend(self.conn, "claude_cli", 88, "execute", ts=db.iso(self.now))
        self.assertEqual(self.worker.process(t), "skipped")
        self.assertEqual(db.get(self.conn, tid)["override_hours"], 1)
        self.assertFalse(self.models["claude_cli"].calls)

    def test_no_override_after_failed_attempt_or_stale_claim(self):
        tid = db.add_task(self.conn, "build something", override_hours=True)
        before = db.get(self.conn, tid)
        db.change(self.conn, tid, run_after=before["run_after"])
        self.assertFalse(db.classify(self.conn, before, "agent"))
        self.assertFalse(db.claim(self.conn, tid, "running", before))
        db.request_override(self.conn, tid)
        self.models["claude_agent"].fail = 1
        self.worker.run(due_only=True)
        task = db.get(self.conn, tid)
        self.assertEqual((task["status"], task["override_hours"]), ("queued", 0))
        self.assertIsNone(self.worker.route(task))

    def test_agent_and_authorized_push_can_override_hours_once(self):
        for target in (None, "example/repo@main"):
            tid = db.add_task(self.conn, "task", tier="agent", override_hours=True, push_target=target)
            row = db.get(self.conn, tid)
            self.assertTrue(row["override_hours"])
            self.assertTrue(db.claim(self.conn, tid, "running", row))
            self.assertFalse(db.get(self.conn, tid)["override_hours"])
            self.assertEqual(db.get(self.conn, tid)["push_target"], target)

    def test_reject_maintenance_and_incompatible_schedule(self):
        for kw in [dict(source=db.REPAIR), dict(run_after=db.iso())]:
            with self.assertRaises(ValueError):
                db.add_task(self.conn, "task", override_hours=True, **kw)
        for fields in (dict(tier="job"), dict(status="running"), dict(status="cancelled")):
            tid = db.add_task(self.conn, "restricted")
            db.update(self.conn, tid, **fields)
            with self.assertRaises(ValueError):
                db.request_override(self.conn, tid)
            self.assertFalse(db.get(self.conn, tid)["override_hours"])

    def test_cli_and_migration_keep_existing_queue_normal(self):
        path = self.cfg["paths"]["db"] = str(Path(self.tmp) / "old.db")
        with contextlib.closing(sqlite3.connect(path)) as old:
            old.executescript("\n".join(line for line in db.SCHEMA.splitlines() if "override_hours" not in line))
            old.execute("INSERT INTO tasks(created_at,updated_at,prompt) VALUES ('a','b','old')")
            old.commit()
        with contextlib.closing(db.connect(path)) as conn, patch.object(config, "load", return_value=self.cfg), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(db.get(conn, 1)["override_hours"], 0)
            self.assertEqual(cli.main(["edit", "1", "--override-hours"]), 0)
            self.assertEqual(db.get(conn, 1)["override_hours"], 1)
            self.assertEqual(cli.main(["edit", "1", "--now"]), 0)
            self.assertEqual(db.get(conn, 1)["override_hours"], 1)
            self.assertEqual(cli.main(["add", "--override-hours", "new"]), 0)
            self.assertEqual(db.get(conn, 2)["override_hours"], 1)
