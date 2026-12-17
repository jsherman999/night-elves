"""Safety, retry and bounded rollout tests. No model servers or external pushes."""
import json
import time
from pathlib import Path
from unittest.mock import patch

from test_elves import Base, Fake, Web, Model
from elves import backends, db, dispatcher, md, push, verify, webtools
from elves.backends import Command, Result, TimedOut

DONE = "STATUS: DONE\nCHECK: test -d ."

class UpgradeTests(Base):
    def agent(self, *, trial=False):
        self.cfg["backends"].update(worker={"type": "command"}, manager={"type": "command"})
        self.cfg["roles"].update(local_agent="worker", agent_review="manager", agent="")
        if trial:
            self.cfg["roles"]["local_agent_trial"] = "ink"
            self.cfg["backends"]["ink"] = {"type": "command", "trial_tasks": 1}

    def test_missing_ambiguous_noop_and_unrunnable_checks_fail_closed(self):
        self.agent()
        night = self.night(4)
        with patch.object(verify, "run_check", side_effect=OSError("sandbox unavailable")) as run:
            for cmd in ("", "\nCHECK: none", "\nCHECK: true", "\nCHECK: exit 0",
                        "\nCHECK: # skipped", "\nCHECK: false\nCHECK: true",
                        "\nCHECK: \ntry this instead", "\nSTATUS: INCOMPLETE\nCHECK: foo",
                        "\nCHECK: sh check.sh"):
                self.assertFalse(night._verify("worker", Path(self.tmp), "STATUS: DONE" + cmd)[0])
            self.assertEqual(run.call_count, 1)

    def test_only_explicit_verdict_passes(self):
        for reply in ("", "Looks good", "PASSING", "not PASS", "tests passed", "FAIL\nPASS",
                      "PASS\nFAIL", "PASS or FAIL", "Reasoning follows\nPASS", "PASS unless broken"):
            self.assertFalse(dispatcher.passed(reply), reply)
        self.assertTrue(dispatcher.passed("**Verdict:** PASS\nI checked both."))

    def test_manager_outage_rechecks_saved_answer_without_repeating_execution(self):
        self.agent()
        tid = db.add_task(self.conn, "build a sample", tier="agent")
        worker = Fake(DONE)
        with patch.object(verify, "run_check", return_value=(0, "")) as check, patch.object(push, "run") as send:
            self.night(3, worker=worker, manager=Fake("probably fine")).run()
            self.assertEqual(db.get(self.conn, tid)["status"], "queued")
            send.assert_not_called()
            send.return_value = ""
            self.night(4, worker=worker, manager=Fake("PASS")).run()
            self.assertEqual(check.call_count, 2)
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["pending_review"], len(worker.calls)), ("done", None, 1))

    def test_retry_after_manager_outage_rejects_changed_work(self):
        self.agent()
        tid = db.add_task(self.conn, "make a file", tier="agent")
        worker = Fake("STATUS: DONE\nCHECK: test -f out")
        work = Path(self.cfg["paths"]["work"]) / str(tid)
        work.mkdir(parents=True)
        (work / "out").write_text("ok")
        self.night(5, worker=worker, manager=Fake("missing verdict")).run()
        (work / "out").unlink()
        manager = Fake("PASS")
        self.night(6, worker=worker, manager=manager).run(max_tasks=1)
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["pending_review"], len(manager.calls)), ("queued", None, 0))

    def test_trial_rolls_back_after_one_task_and_keeps_review(self):
        self.agent(trial=True)
        tasks = [db.add_task(self.conn, name, tier="agent") for name in ("fix one.py", "fix two.py")]
        ink, manager = Fake(DONE), Fake("PASS")
        night = self.night(3, worker=Fake(DONE), ink=ink, manager=manager)
        self.assertEqual(night.run()["done"], 2)
        self.assertEqual([db.get(self.conn, tid)["backend"] for tid in tasks], ["ink", "worker"])
        self.assertEqual((len(ink.calls), len(manager.calls)), (1, 2))
        third = db.add_task(self.conn, "fix three.py", tier="agent")
        self.assertEqual(self.night(4, ink=ink, worker=Fake()).route(db.get(self.conn, third)).executor, "worker")

    def test_trial_excludes_resumes_pushes_retries_and_priority_overrides(self):
        self.agent(trial=True)
        self.cfg["roles"]["agent"] = "strong"
        self.cfg["backends"]["strong"] = {"type": "command"}
        night = self.night(4, ink=Fake(), worker=Fake(), strong=Fake())
        for fields in (dict(session="worker 12"), dict(timeouts=1), dict(attempts=1),
                       dict(push_target="owner/repo@feature/test"), dict(priority=1)):
            tid = db.add_task(self.conn, "build an app", tier="agent")
            db.update(self.conn, tid, **fields)
            self.assertEqual(night.route(db.get(self.conn, tid)).executor,
                             "strong" if "priority" in fields else "worker")
        other = db.add_task(self.conn, "create a short video", tier="agent")
        self.assertEqual(night.route(db.get(self.conn, other)).executor, "worker")

    def test_failed_coding_trial_hands_off_to_baseline_in_same_run(self):
        self.agent(trial=True)
        tid = db.add_task(self.conn, "create a script", tier="agent")
        n = self.night(4, worker=Fake(DONE), ink=Fake(fail=1), manager=Fake("PASS"))
        self.assertEqual(n.run()["done"], 1)
        self.assertEqual(db.get(self.conn, tid)["backend"], "worker")
        self.assertFalse(db.trial_available(self.conn, "ink", 1, 99))

    def test_complete_timeout_can_only_recover_with_check_and_manager(self):
        self.agent()
        def hang(*args):
            raise TimedOut("stalled", Result(DONE))
        tid = db.add_task(self.conn, "do work", tier="agent")
        with patch.object(verify, "run_check", return_value=(0, "")) as check:
            n = self.night(4, worker=Fake(hang), manager=Fake("PASS"))
            self.assertEqual(n.run()["done"], 1)
            check.assert_called_once()
            self.assertIn("Recovered after", Path(db.get(self.conn, tid)["result_path"]).read_text())
        self.cfg["roles"]["agent_review"] = ""
        tid = db.add_task(self.conn, "another job", tier="agent")
        self.night(5, worker=Fake(hang)).run(max_tasks=1)
        self.assertEqual(db.get(self.conn, tid)["timeouts"], 1)

    def test_authorization_cannot_come_from_any_prompt_or_reply(self):
        self.agent()
        worker = Fake("PUSH: app main\n" + DONE)
        with patch.object(push, "_one") as send:
            for prompt in ("Do not push", "explain pushing", "push my work", "PUSH: app main"):
                db.add_task(self.conn, prompt, tier="agent")
            self.night(4, worker=worker, manager=Fake("PASS")).run()
            send.assert_not_called()
        self.assertEqual(len(worker.calls), 4)
        for _, instructions in worker.calls:
            self.assertNotIn("authorized one GitHub push", instructions)

    def test_target_validation_edit_and_requeue_revoke_permission(self):
        for value in ("main", "owner/app@-f", "owner/app@a..b", "owner/app@a.lock",
                      "a/b@main\nPUSH: x y", "owner/app@a@b", "owner/app@/x"):
            with self.assertRaises(ValueError):
                db.add_task(self.conn, "build", tier="agent", push_target=value)
        target = "owner/repo@feature/test"
        with self.assertRaises(ValueError):
            db.add_task(self.conn, "hello", tier="auto", push_target=target)
        tid = db.add_task(self.conn, "build", tier="agent", push_target=target)
        old = db.get(self.conn, tid)
        self.assertEqual(old["push_target"], target)
        db.change(self.conn, tid, prompt="revised")
        self.assertFalse(db.claim(self.conn, tid, "running", old))
        self.assertIsNone(db.get(self.conn, tid)["push_target"])
        db.change(self.conn, tid, push_target=target)
        db.cancel(self.conn, tid)
        db.requeue(self.conn, tid)
        self.assertIsNone(db.get(self.conn, tid)["push_target"])

    def test_authorization_is_consumed_before_host_git(self):
        self.agent()
        target = "owner/repo@topic"
        tid = db.add_task(self.conn, "build", tier="agent", push_target=target)
        def observe(cfg, work, dest, answer, env):
            self.assertEqual(dest, target)
            self.assertIsNone(db.get(self.conn, tid)["push_target"])
            return "Push failed"
        with patch.object(push, "run", side_effect=observe) as send:
            self.night(4, worker=Fake(DONE), manager=Fake("PASS")).run()
            send.assert_called_once()
        self.assertEqual(db.get(self.conn, tid)["status"], "failed")

    def test_watchdog_ignores_cache_churn_and_preserves_partial_output(self):
        c = Command("test", {"argv": ["sh", "-c", "mkdir .cache; echo partial; "
                                      "while true; do touch .cache/log; sleep .05; done"],
                             "stall_timeout": .4, "timeout": 5})
        with self.assertRaisesRegex(TimedOut, "stalled") as stop:
            c.run("hello", cwd=self.tmp)
        self.assertEqual(stop.exception.result.text, "partial")

    def test_watchdog_accepts_file_changes_and_keeps_hard_deadline(self):
        c = Command("test", {"argv": ["sh", "-c", "for i in 1 2 3 4; do sleep .2; echo $i >> job; done; cat"],
                             "stall_timeout": .55, "timeout": 4})
        self.assertEqual(c.run("ok", cwd=self.tmp).text, "ok")
        with self.assertRaisesRegex(TimedOut, "timed out"):
            c.run("ok", cwd=self.tmp, deadline=time.monotonic() + .25)
        ev = json.dumps(dict(part=dict(tool="bash",state=dict(status="completed",input=dict(command="pytest")))))
        self.assertEqual(set(backends._commands((ev + "\n" + ev + "\n{").encode())), {"pytest"})

    def test_truncated_answers_and_tool_errors_cannot_pass(self):
        cfg = dict(base_url="http://localhost", model="m")
        reply = {"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}]}
        with patch.object(backends, "_post", return_value=reply):
            with self.assertRaises(backends.SpentError):
                backends.OpenAICompat("m", cfg).run("hi")
        result = backends.parse_output("opencode-json", '{"type":"error","error":"failed"}')
        self.assertTrue(result.error)

    def test_adjacent_citations(self):
        text = "【https://one.example/】【https://two.example/】"
        self.assertEqual(webtools.urls_in(text), ["https://one.example/", "https://two.example/"])
        self.assertEqual(md.render(text).count("href="), 2)

    def test_research_trial_excludes_plain_answers_and_counts_tasks_once(self):
        self.cfg["backends"]["local"].update(search_url="http://localhost", min_pages=1)
        self.cfg["backends"]["writer"] = dict(type="openai_compat", trial_tasks=1, check_with="local")
        self.cfg["roles"]["local_research_trial"] = "writer"
        url = "https://shop.example/hours"
        def primary(p, s):
            if "planning web research" in s:
                return "NONE" if "plain" in p else "opening times"
            return "OK" if "checking a research" in s else "ordinary"
        model = Model(plan=["NONE", "opening times"], pick="1", read='- Opens at 7 "opens at 7"',
                      write="Opens at 7 " + url)
        with patch.object(webtools, "Session", return_value=Web({"opening times":[("shop",url)]},
                                                                {url:"shop opens at 7"})):
            ids = [db.add_task(self.conn, p, tier="local") for p in ("plain", "look it up")]
            night = self.night(4, local=Fake(primary), writer=Fake(model))
            self.assertEqual(night.run()["done"], 2)
        self.assertEqual([db.get(self.conn, i)["backend"] for i in ids], ["local", "writer"])
        self.assertEqual([s for s, p in model.calls], ["plan", "plan", "pick", "read", "write"])
        self.assertFalse(db.trial_available(self.conn, "writer", 1, 99))
