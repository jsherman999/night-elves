"""Isolation and host checks for automated Night Elves repairs."""
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from test_elves import Base, Fake
from elves import db, dispatcher, publish, site_checks, site_repairs, site_soak


class SiteRepairTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["github"]["owner"] = "jsherman999"
        self.cfg["push"].update(github_app=True, prompt_targets=True, owners=["jsherman999"])
        self.cfg["jobs"].update(night_elves_soak="jsherman999/night-elves-soak@main",
                                night_elves_explore=True, night_elves_repair=True)
        site_soak.schedule(self.conn, self.cfg, datetime(2026, 12, 23, 0, 50).astimezone())
        db.update(self.conn, 1, status="running")
        self.issue = site_checks.Failure("browser", "Save", "form lost destination")

    def test_controller_child_survives_worker_interleaving_even_while_publishing(self):
        kid = db.add_task(self.conn, "Edit", source="web", parent_id=1, override_hours=True)
        other = db.add_task(self.conn, "User work", override_hours=True)
        self.assertEqual(db.next_task(self.conn)["id"], other)
        db.update(self.conn, kid, status="running", publish_state="sending")
        db.requeue_stale(self.conn)
        t = db.get(self.conn, kid)
        self.assertEqual((t["status"], t["publish_state"]), ("running", "sending"))
        with self.conn:
            site_soak.stop_children(self.conn, 1)
        self.assertEqual(db.get(self.conn, kid)["publish_state"], "failed")
        self.assertEqual(db.get(self.conn, other)["status"], "queued")

    def test_browser_signature_bound_to_exact_job_and_input(self):
        ticket = site_soak.ticket("abc", 1, "test", "auto")
        self.assertEqual(site_soak.authenticate(self.conn, "abc", ticket, "test", "auto"), 1)
        for key, prompt, tier in (("def","test","auto"), ("abc","other","auto"), ("abc","test","agent")):
            with self.assertRaises(ValueError):
                site_soak.authenticate(self.conn, key, ticket, prompt, tier)
        db.update(self.conn, 1, status="done")
        with self.assertRaises(ValueError):
            site_soak.authenticate(self.conn, "abc", ticket, "test", "auto")

    def test_double_failure_queues_one_fixed_child_and_no_live_replay(self):
        with patch.object(site_repairs, "revision", return_value="a"*40), \
                patch.object(site_checks, "probe", side_effect=self.issue) as replay:
            for _ in range(2):
                with self.assertRaises(site_checks.Failure):
                    site_checks.exercise(self.cfg, self.conn, 1, lambda _: None)
        self.assertEqual(replay.call_count, 4)
        self.assertEqual(len(db.list_tasks(self.conn)), 2)
        t = db.next_task(self.conn)
        self.assertEqual((t["parent_id"], t["source"], t["push_target"]),
                         (1, db.UI_REPAIR, site_repairs.TARGET))
        self.assertEqual(site_repairs.record(self.cfg, self.conn, t)["seed"], 1)
        with self.assertRaises(ValueError):
            db.change(self.conn, t["id"], prompt="replace all files")
        self.cfg["jobs"]["night_elves_repair"] = False
        self.assertEqual(self.night(1).process(t), "skipped")

    def test_transient_and_different_failure_never_publish(self):
        for effects in ([self.issue, None], [ValueError("endpoint unavailable")],
                        [self.issue, site_checks.Failure("browser","another","issue")]):
            with patch.object(site_checks, "probe", side_effect=effects), self.assertRaises(ValueError):
                site_checks.exercise(self.cfg, self.conn, 1, lambda _: None)
        self.assertEqual(len(db.list_tasks(self.conn)), 1)

    def test_host_rejects_unrelated_edits_and_replaced_tests(self):
        sha = "1"*40
        row = {"revision":sha, "signature":"s"}
        test = site_repairs.regression(sha, "s")
        for item in ("M\tREADME.md", "M\telf.py", "M\telves/site_checks.py", "M\ttests/test_elves.py",
                     "M\telves/publish.py", "D\telves/pages.py"):
            with patch.object(site_repairs, "git", side_effect=[sha, f"A\t{test}\n{item}"]), self.assertRaises(ValueError):
                site_repairs.changes(None, "2"*40, row)

    def test_publication_calls_studio_verification_after_verified_push(self):
        with patch.object(site_repairs, "revision", return_value="f"*40):
            tid = site_repairs.queue(self.cfg,self.conn,1,1,self.issue)
        db.update(self.conn, tid, publish_target=site_repairs.TARGET, publish_oid="a"*40,
                  publish_stage="review_fixture", push_target=None, publish_state="sending",
                  status="running")
        night = self.night(3)
        with patch.object(publish, "send", return_value="sent") as push, \
                patch.object(site_repairs, "deploy", side_effect=ValueError("busy")):
            self.assertEqual(night._publish(tid), "failed")
            self.assertEqual(db.get(self.conn, tid)["publish_state"], "service_failed")
            db.retry_publish(self.conn, tid, site_repairs.TARGET, "a"*40)
            with patch.object(publish, "confirm_head"), patch.object(site_repairs, "deploy", return_value="ok"), \
                    patch.object(publish, "discard"):
                self.assertEqual(night.process(db.get(self.conn,tid)), "done")
            push.assert_called_once()

    def test_arithmetic_does_not_invoke_classifier_or_add_a_disclaimer(self):
        self.cfg["roles"]["classifier"] = "local"
        text = "Night Elves browser soak #64. What is 17 + 25? Reply only with the number."
        kid = db.add_task(self.conn, text)
        night = self.night(3, local=Fake("42"))
        task = night.size_up(db.get(self.conn,kid))
        self.assertEqual(task["needs"], "answer")
        self.assertFalse(self.fakes["local"].calls)
        self.cfg["backends"]["local"]["search_url"] = "http://127.0.0.1:8888"
        with patch.object(dispatcher.research, "run", return_value=None):
            answer, _ = night._research(task, "local", text, [])
        self.assertEqual(answer, "42")
        self.assertIsNone(dispatcher.classification("42"))
        self.assertIsNone(dispatcher.classification("AGENT or WEB"))
        self.assertIsNone(dispatcher.classification("The answer is 42"))
        self.assertEqual(dispatcher.classification("**WEB**"), "web")
        self.assertFalse(dispatcher.ARITHMETIC.fullmatch("What is 1 + 2? Write the answer to a file."))

    def test_browser_checks_the_actual_answer(self):
        result = Path(self.tmp) / "answer.md"
        for wrong in ("43", "42\n---\nextra", "the answer is 42"):
            result.write_text("## Result (nano)\n" + wrong)
            with self.assertRaises(ValueError):
                site_soak.check_answer({"result_path":str(result), "id":99})
