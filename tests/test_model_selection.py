"""Exercise the Studio routing roles without network access or a production database."""
from pathlib import Path
from unittest.mock import patch

from test_elves import Base, Fake
from elves import config, db, verify

DONE = "STATUS: DONE\nCHECK: test -d ."
SMALL = "Fix a typo in label.py and run pytest"


class ModelSelection(Base):
    def setUp(self):
        super().setUp()
        self.cfg["roles"].update(local_agent="baseline", local_agent_trial="routine",
                                 small_agent_trial="small", agent_review="manager", agent="strong",
                                 local_vision="general", precision_vision="fields",
                                 vision_fallback="fields")
        for name in ("small", "routine", "baseline", "manager", "strong"):
            self.cfg["backends"][name] = dict(type="command", session_args=["{session}"])
        for name in ("small", "routine"):
            self.cfg["backends"][name]["trial_tasks"] = 1
        for name in ("general", "fields"):
            self.cfg["backends"][name] = dict(type="openai_compat", vision=True)

    def workers(self, **overrides):
        models = dict(small=Fake(DONE), routine=Fake(DONE), baseline=Fake(DONE),
                      strong=Fake(DONE), manager=Fake("PASS"), general=Fake(), fields=Fake())
        return self.night(4, **{**models, **overrides})

    def test_task_and_acceptance_criteria_select_worker(self):
        night = self.workers()
        for prompt, criteria, expected in [
                (SMALL, "", "small"),
                ("Make a small edit in label.py", "Run existing unit tests", "small"),
                ("Make a small edit in label.py", "", "routine"),
                ("Fix a typo in label.py but don't run pytest", "", "routine"),
                ("Implement inventory CLI", "Run pytest", "routine"),
                ("One-line change to auth.py", "Run pytest", "routine"),
                ("Audit GitHub Pages links with Python", "", "baseline"),
                ("Implement a log parser", "", "baseline"),
                ("Fix rejected schedule.py change", "", "baseline"),
                (SMALL, "Preserve regular expressions", "baseline"),
                ("Render a short video", "", "baseline")]:
            with self.subTest(prompt=prompt, criteria=criteria):
                tid = db.add_task(self.conn, prompt, tier="agent", criteria=criteria)
                self.assertEqual(night.route(db.get(self.conn, tid)).executor, expected)

    def test_hard_tasks_pushes_existing_sessions_and_escalation(self):
        night = self.workers()
        for fields, expected in [
                (dict(priority=3), "strong"), (dict(session="baseline 1"), "baseline"),
                (dict(push_target="owner/repo@main"), "baseline"),
                (dict(attempts=1, timeouts=1), "strong"), (dict(timeouts=2), "strong")]:
            tid = db.add_task(self.conn, SMALL, tier="agent")
            db.update(self.conn, tid, **fields)
            self.assertEqual(night.route(db.get(self.conn, tid)).executor, expected)

    def test_pilots_have_separate_lifetime_caps_and_keep_manager(self):
        for expected in ("small", "routine", "baseline"):
            tid = db.add_task(self.conn, SMALL, tier="agent")
            self.assertEqual(self.workers().run()["done"], 1)
            self.assertEqual(db.get(self.conn, tid)["backend"], expected)
            self.assertEqual(len(self.fakes["manager"].calls), 1)

    def test_small_worker_error_switches_to_routine_without_resuming_wrong_model(self):
        tid = db.add_task(self.conn, SMALL, tier="agent")
        n = self.workers(small=Fake(fail=1))
        self.assertEqual(n.run()["done"], 1)
        self.assertEqual(db.get(self.conn, tid)["backend"], "routine")
        self.assertIn("boom", self.fakes["routine"].calls[0][0])
        self.assertNotEqual(self.fakes["small"].args, self.fakes["routine"].args)

    def test_reviewer_rejection_uses_baseline_with_feedback(self):
        tid = db.add_task(self.conn, SMALL, tier="agent")
        verdicts = iter(["FAIL\nFix the empty input.", "PASS"])
        n = self.workers(manager=Fake(lambda *_: next(verdicts)))
        self.assertEqual(n.run()["done"], 1)
        self.assertEqual(db.get(self.conn, tid)["backend"], "baseline")
        self.assertIn("Fix the empty input", self.fakes["baseline"].calls[0][0])
        self.assertFalse(self.fakes["routine"].calls)

    def test_pending_review_survives_exhausted_pilot(self):
        tid = db.add_task(self.conn, SMALL, tier="agent")
        self.workers(manager=Fake("unclear")).run()
        self.assertTrue(db.get(self.conn, tid)["pending_review"])
        self.assertEqual(self.workers().run()["done"], 1)
        self.assertEqual(db.get(self.conn, tid)["backend"], "small")
        self.assertEqual(len(self.fakes["manager"].calls), 1)
        for name in ("small", "routine", "baseline"):
            self.assertFalse(self.fakes[name].calls)

    def pdf(self, prompt, **kw):
        return db.add_task(self.conn, prompt, tier="local", vision=True,
                           files=[dict(kind="pdf", name="test.pdf", pages=1)], **kw)

    def test_pdf_selection_uses_criteria_and_handles_model_outages(self):
        n = self.workers()
        normal = db.get(self.conn, self.pdf("Summarize this report"))
        exact = db.get(self.conn, self.pdf("Read invoice", criteria="Preserve leading zeros"))
        self.assertEqual(n.route(normal).executor, "general")
        self.assertEqual(n.route(exact).executor, "fields")
        n.down.add("fields")
        self.assertEqual(n.route(exact).executor, "general")
        n.down.add("general")
        self.assertIsNone(n.route(exact))

    def test_nested_pdf_result_retries_on_other_local_model(self):
        tid = self.pdf("Return only a JSON array [cycle, worker, failed_task] as strings.")
        n = self.workers(fields=Fake('[["01","02","03"]]'), general=Fake('["01","02","03"]'))
        with patch.object(n, "_attach", return_value=("Read fields", None, [])):
            self.assertEqual(n.run()["done"], 1)
        t = db.get(self.conn, tid)
        self.assertEqual((t["attempts"], t["backend"]), (1, "general"))

    def test_json_retry_stays_local_and_omits_research_note(self):
        self.cfg["backends"]["local"]["search_url"] = "http://localhost"
        responses = iter(["NONE", "NaN", "NONE", '{"ok":true}'])
        tid = db.add_task(self.conn, "Return only a JSON object", tier="local")
        n = self.workers(local=Fake(lambda *_: next(responses)))
        self.assertEqual(n.run()["done"], 1)
        t = db.get(self.conn, tid)
        self.assertEqual((t["attempts"], t["backend"]), (1, "local"))
        result = Path(t["result_path"]).read_text().split("## Result (local)")[1]
        self.assertEqual(result.strip(), '{"ok":true}')
        self.assertTrue(verify.json_error("Output JSON only", "NaN"))
        self.assertTrue(verify.json_error("Return a JSON object", "[]"))
        self.assertFalse(verify.json_error("Explain the attached data.json", "An explanation"))
        self.assertFalse(verify.json_error("Do not return JSON", "An explanation"))

    def test_prose_can_switch_writers_after_no_search_decision(self):
        self.cfg["roles"]["local_fallback"] = "general"
        self.cfg["backends"]["local"]["search_url"] = "http://localhost"
        replies = iter(["NONE", ""])
        tid = db.add_task(self.conn, "Write a haiku", tier="local")
        n = self.workers(local=Fake(lambda *_: next(replies)), general=Fake("Snow falls"))
        self.assertEqual(n.run()["done"], 1)
        self.assertEqual(db.get(self.conn, tid)["backend"], "general")
        self.assertEqual(len(self.fakes["general"].calls), 1)

    def test_writer_outage_never_sends_json_or_web_work_to_plain_fallback(self):
        self.cfg["roles"]["local_fallback"] = "general"
        n = self.workers()
        n.down.add("local")
        def route(prompt, needs):
            tid = db.add_task(self.conn, prompt, tier="local")
            db.update(self.conn, tid, needs=needs)
            return n.route(db.get(self.conn, tid))
        self.assertEqual(route("Write a haiku", "answer").executor, "general")
        self.assertIsNone(route("Return only JSON", "answer"))
        self.assertIsNone(route("Find fresh sources", "web"))

    def test_failed_routine_pilot_hands_off_to_baseline_even_with_small_slots(self):
        tid = db.add_task(self.conn, "Implement a CLI feature", tier="agent")
        n = self.workers(routine=Fake(fail=1))
        self.assertEqual(n.run()["done"], 1)
        self.assertEqual(db.get(self.conn, tid)["backend"], "baseline")
        self.assertFalse(self.fakes["small"].calls)
        self.assertEqual(len(self.fakes["manager"].calls), 1)

    def test_invalid_pilot_configuration_is_rejected(self):
        p = Path(self.tmp, "config.toml")
        for entry in ('small_agent_trial = "absent"', 'precision_vision = "absent"',
                      'small_agent_trial = "sample"\nlocal_agent_trial = "sample"'):
            p.write_text('[roles]\n' + entry + '\n[backends.sample]\ntype="command"\ntrial_tasks=5')
            with self.assertRaises(ValueError):
                config.load(str(p))
