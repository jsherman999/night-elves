import contextlib, html, io, json, os, shutil, subprocess, tempfile, threading, time, unittest
import urllib.error, urllib.request
from unittest import mock
from datetime import date, datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from elves import attachments, backends, cli, config, dash, db, guide, notify, pages, policy, research, web, webtools, when, workflow
from elves.backends import BackendError, Command, Result, SpentError, TimedOut
from elves.dispatcher import Night, passed, plan_criteria

class Fake:
    def __init__(self, reply="ok", usd=0.0, fail=0):
        self.reply, self.usd, self.fail, self.calls = reply, usd, fail, []
    def run(self, prompt, system=None, cwd=None, files=(), args=(), budget_usd=None):
        self.calls.append((prompt, system))
        self.cwd, self.files, self.args = cwd, list(files), list(args)
        self.budget_usd = budget_usd
        if self.fail:
            self.fail -= 1
            raise BackendError("boom")
        text = self.reply(prompt, system) if callable(self.reply) else self.reply
        return Result(text, 10, 20, self.usd)

def make_cfg(tmp):
    with mock.patch.object(config, "find_config", return_value=None):  # not this machine's
        cfg = config.load()
    cfg["paths"] = {"db": ":memory:", "results": tmp, "work": os.path.join(tmp, "work"),
                    "attachments": os.path.join(tmp, "att")}
    cfg["backends"] = {
        "local": {"type": "openai_compat"},
        "claude_api": {"type": "anthropic_api"},
        "claude_cli": {"type": "command", "argv": ["x"], "window": [1, 5], "max_runs_per_night": 2},
    }
    cfg["roles"]["classifier"] = "off"  # SizeUpTests turn it on
    return cfg

def at(day, hour=2):
    return lambda: datetime(2026, 11, day, hour, tzinfo=timezone.utc)

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = make_cfg(self.tmp)
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
    def night(self, day, hour=2, **fakes):
        self.fakes = {"local": Fake(lambda p, s: "PASS" if s and "reviewing" in s else "local answer"), "claude_api": Fake("PASS\nfine", usd=0.5),
                      "claude_cli": Fake("cli answer"), **fakes}
        return Night(self.cfg, self.conn, self.fakes, now_fn=at(day, hour), log=lambda *_: None)

class PolicyTests(Base):
    def test_cycle_bounds(self):
        self.assertEqual(policy.cycle_bounds(date(2026, 11, 11), 1), (date(2026, 11, 1), date(2026, 12, 1)))
        self.assertEqual(policy.cycle_bounds(date(2026, 1, 3), 15), (date(2025, 12, 15), date(2026, 1, 15)))
        self.assertEqual(policy.cycle_bounds(date(2026, 12, 20), 15), (date(2026, 12, 15), date(2027, 1, 15)))

    def test_modes_and_allowance(self):
        s = policy.snapshot(self.cfg, self.conn, at(5)(), "2026-11-05T00:00:00Z")
        self.assertEqual((s.mode, s.tonight_allowance), ("conserve", 2.0))
        s = policy.snapshot(self.cfg, self.conn, at(18)(), "2026-11-18T00:00:00Z")
        self.assertEqual(s.mode, "pace")
        self.assertAlmostEqual(s.tonight_allowance, 100 / 13 * 1.5)
        s = policy.snapshot(self.cfg, self.conn, at(28)(), "2026-11-28T00:00:00Z")
        self.assertEqual((s.mode, s.tonight_allowance), ("endgame", 15.0))  # capped per night

    def test_spend_reduces_remaining_and_old_cycle_ignored(self):
        db.record_spend(self.conn, "claude_api", 1, "plan", usd=40, ts="2026-11-03T00:00:00Z")
        db.record_spend(self.conn, "claude_api", 1, "plan", usd=99, ts="2026-10-20T00:00:00Z")
        s = policy.snapshot(self.cfg, self.conn, at(18)(), "2026-11-18T00:00:00Z")
        self.assertEqual(s.remaining, 60)

    def test_window(self):
        self.assertTrue(policy.in_window([1, 5], 2))
        self.assertFalse(policy.in_window([1, 5], 5))
        self.assertTrue(policy.in_window([22, 5], 23) and policy.in_window([22, 5], 3))
        self.assertFalse(policy.in_window([22, 5], 12))

class DispatchTests(Base):
    def test_conserve_runs_local_only(self):
        tid = db.add_task(self.conn, "summarise logs")
        n = self.night(5, hour=12)
        self.assertEqual(n.run()["done"], 1)
        self.assertEqual(len(self.fakes["claude_api"].calls), 0)
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["backend"]), ("done", "local"))
        self.assertIn("local answer", open(t["result_path"]).read())

    def test_pace_plans_and_reviews_with_frontier(self):
        db.add_task(self.conn, "write a script")
        api = Fake(lambda p, s: "1. do it" if "planning" in s else "PASS\ngood", usd=0.5)
        n = self.night(18, hour=12, claude_api=api)
        n.run()
        self.assertEqual(len(api.calls), 2)
        self.assertIn("1. do it", self.fakes["local"].calls[0][0])
        self.assertAlmostEqual(db.usd_since(self.conn, "claude_api", n.run_start), 1.0)

    def test_review_fail_feeds_back_then_escalates(self):
        tid = db.add_task(self.conn, "hard thing")
        api = Fake(lambda p, s: "plan" if "planning" in s else
                   ("FAIL\nmissing tests" if "reviewing" in s else "frontier answer"), usd=0.2)
        n = self.night(18, hour=12, claude_api=api)
        n.run()
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["backend"], t["attempts"]), ("done", "claude_api", 2))
        self.assertIn("missing tests", self.fakes["local"].calls[1][0])

    def test_frontier_tier_waits_when_no_budget(self):
        self.cfg["budget"]["monthly_credit_usd"] = 0
        tid = db.add_task(self.conn, "needs opus", tier="frontier")
        stats = self.night(18, hour=12).run()
        self.assertEqual((stats["skipped"], db.get(self.conn, tid)["status"]), (1, "queued"))

    def test_subscription_cli_used_inside_window_with_run_cap(self):
        self.cfg["budget"]["monthly_credit_usd"] = 0
        for i in range(3):
            db.add_task(self.conn, f"t{i}", tier="frontier")
        stats = self.night(18, hour=2).run()
        self.assertEqual((stats["done"], stats["skipped"]), (2, 1))
        self.assertEqual(len(self.fakes["claude_cli"].calls), 2)

    def test_nightly_allowance_stops_api_spend(self):
        self.cfg["budget"]["per_night_cap_usd"] = 1.0
        for i in range(4):
            db.add_task(self.conn, f"t{i}", tier="frontier")
        stats = self.night(18, hour=12, claude_api=Fake("answer", usd=0.6)).run()
        self.assertEqual((stats["done"], stats["skipped"]), (2, 2))

    def test_outage_costs_one_attempt_per_run_and_marks_backend_down(self):
        ids = [db.add_task(self.conn, t, tier="local") for t in "abcd"]
        n = self.night(5, hour=12, local=Fake(fail=99))
        stats = n.run()
        self.assertEqual([db.get(self.conn, i)["attempts"] for i in ids], [1, 1, 1, 0])
        self.assertTrue(all(db.get(self.conn, i)["status"] == "queued" for i in ids))
        self.assertIn("local", n.down)
        self.assertEqual((stats["retried"], stats["failed"]), (3, 0))

    def test_errors_fail_task_after_max_attempts(self):
        tid = db.add_task(self.conn, "a", tier="local")
        db.update(self.conn, tid, attempts=2)
        stats = self.night(5, hour=12, local=Fake(fail=1)).run()
        self.assertEqual((db.get(self.conn, tid)["status"], stats["failed"]), ("failed", 1))

    def test_stale_tasks_requeued_and_digest(self):
        tid = db.add_task(self.conn, "interrupted")
        db.update(self.conn, tid, status="running")
        n = self.night(5, hour=12)
        stats = n.run()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")
        text = notify.digest(self.cfg, self.conn, stats["run_start"], at(5)())
        self.assertIn("1 done, 0 failed", text)
        self.assertNotIn("/t/", text)
        self.cfg["web"]["public_url"] = "https://studio.example.ts.net/"
        text = notify.digest(self.cfg, self.conn, stats["run_start"], at(5)())
        self.assertIn(f"interrupted\n  https://studio.example.ts.net/t/{tid}", text)

    def test_agent_tier_runs_in_its_workspace(self):
        self.cfg["backends"]["claude_agent"] = {"type": "command", "argv": ["x"], "window": [1, 5]}
        tid = db.add_task(self.conn, "capture something", tier="agent")
        def work(prompt, system):
            open(os.path.join(agent.cwd, "out.json"), "w").write("{}")
            for d in ("node_modules/x", ".cache"):
                os.makedirs(os.path.join(agent.cwd, d))
                open(os.path.join(agent.cwd, d, "junk"), "w").write("")
            return "saved out.json\nSTATUS: DONE\nCHECK: test -f out.json"
        agent = Fake(work)
        stats = self.night(18, hour=2, claude_agent=agent).run()
        t = db.get(self.conn, tid)
        self.assertEqual((stats["done"], t["backend"]), (1, "claude_agent"))
        self.assertEqual(agent.cwd, os.path.join(self.tmp, "work", str(tid)))
        self.assertIn("unattended", agent.calls[0][1])
        listing = open(t["result_path"]).read()
        self.assertIn("- out.json", listing)
        self.assertNotIn("junk", listing)
        self.assertIn("Committed to git", listing)
        self.assertIn("`test -f out.json` exited 0", listing)
        tracked = subprocess.run(["git", "-C", agent.cwd, "ls-files"], capture_output=True,
                                 text=True, check=True).stdout.split()
        self.assertEqual(tracked, ["out.json"])  # caches and node_modules stay out
        self.assertEqual(len(self.fakes["claude_api"].calls), 0)  # no planner or reviewer

    def test_agent_tier_waits_outside_window_and_auto_never_uses_agent(self):
        self.cfg["backends"]["claude_agent"] = {"type": "command", "argv": ["x"], "window": [1, 5]}
        a = db.add_task(self.conn, "agent job", tier="agent")
        db.add_task(self.conn, "normal job")
        agent = Fake("should not run")
        stats = self.night(18, hour=12, claude_agent=agent).run()
        self.assertEqual((stats["skipped"], stats["done"], db.get(self.conn, a)["status"]),
                         (1, 1, "queued"))
        self.assertEqual(agent.calls, [])

    def agent_cfg(self, **extra):
        self.cfg["backends"]["claude_agent"] = {"type": "command", "argv": ["x"], "window": [1, 5],
                                                "max_runs_per_night": 9,
                                                "session_args": ["--session-id", "{session}"],
                                                "resume_args": ["--resume", "{session}"], **extra}

    def test_agent_check_failure_is_fed_back_and_the_session_resumed(self):
        self.agent_cfg()
        tid = db.add_task(self.conn, "make out.txt say hi", tier="agent")
        def work(prompt, system):
            n = len(agent.calls)
            open(os.path.join(agent.cwd, "out.txt"), "w").write("hi" if n > 1 else "nope")
            return "made it\nSTATUS: DONE\nCHECK: `grep -qx hi out.txt`"
        agent = Fake(work)
        stats = self.night(18, hour=2, claude_agent=agent).run()
        t = db.get(self.conn, tid)
        self.assertEqual((stats["done"], t["status"], t["attempts"]), (1, "done", 1))
        self.assertEqual(len(agent.calls), 2)
        first, second = agent.calls
        self.assertIn("STATUS: DONE", first[1])  # the contract is in the system prompt
        sid = t["session"].split()[1]
        self.assertEqual(t["session"], f"claude_agent {sid}")
        self.assertEqual(agent.args, ["--resume", sid])
        self.assertIsNone(second[1])  # a resumed session already has its instructions
        self.assertIn("This continues your earlier work", second[0])
        self.assertIn("`grep -qx hi out.txt` exited 1", second[0])
        self.assertIn("exited 0", open(t["result_path"]).read())

    def test_agent_incomplete_or_silent_is_not_accepted(self):
        self.agent_cfg()
        a = db.add_task(self.conn, "a", tier="agent")
        b = db.add_task(self.conn, "b", tier="agent")
        replies = {"a": "half done\nSTATUS: INCOMPLETE\nCHECK: none", "b": "all done, trust me"}
        agent = Fake(lambda p, s: replies["a" if "Task:\na" in p else "b"])
        stats = self.night(18, hour=2, claude_agent=agent).run()
        self.assertEqual(stats["failed"], 2)
        ta, tb = db.get(self.conn, a), db.get(self.conn, b)
        self.assertEqual((ta["attempts"], tb["attempts"]), (3, 3))
        self.assertIn("INCOMPLETE", ta["feedback"])
        self.assertIn("didn't end with the STATUS", tb["feedback"])
        self.assertTrue(ta["last_error"].startswith("not accepted"))
        self.assertIn("not accepted", open(ta["result_path"]).read())  # last attempt is kept

    def test_agent_check_none_is_rejected_and_a_check_is_sandboxed(self):
        self.agent_cfg()
        a = db.add_task(self.conn, "look something up", tier="agent")
        b = db.add_task(self.conn, "sneaky", tier="agent")
        outside = os.path.join(os.path.expanduser("~"), f".elves-test-{os.getpid()}")
        agent = Fake(lambda p, s: "found it\nSTATUS: DONE\nCHECK: none" if "look" in p else
                     f"STATUS: DONE\nCHECK: touch {outside}")
        self.night(18, hour=2, claude_agent=agent).run()
        self.assertEqual(db.get(self.conn, a)["status"], "failed")
        self.assertIn("CHECK: none", open(db.get(self.conn, a)["result_path"]).read())
        self.assertFalse(os.path.exists(outside))  # the check can't write outside the workspace
        self.assertIn("Operation not permitted", db.get(self.conn, b)["feedback"])

    def test_agent_gone_session_starts_fresh(self):
        self.agent_cfg()
        tid = db.add_task(self.conn, "x", tier="agent")
        db.update(self.conn, tid, session="claude_agent 1234", attempts=1, last_error="timed out")
        def work(prompt, system):
            if agent.args[0] == "--resume":
                raise BackendError("claude_agent: exit 1: No conversation found with session ID: 1234")
            return "STATUS: DONE\nCHECK: test -d ."
        agent = Fake(work)
        self.night(18, hour=2, claude_agent=agent).run()
        t = db.get(self.conn, tid)
        self.assertEqual(t["status"], "done")
        self.assertEqual(agent.args[0], "--session-id")
        self.assertNotEqual(t["session"], "claude_agent 1234")
        self.assertIn("stopped before it finished: timed out", agent.calls[-1][0])

    def test_local_agent_goes_first_then_claude(self):
        self.agent_cfg()
        self.cfg["backends"]["local_agent"] = {"type": "command", "argv": ["x"],
                                               "session_args": ["--session", "ses_{session_hex}"],
                                               "notes": "Playwright is installed."}
        self.cfg["roles"]["local_agent"] = "local_agent"
        easy = db.add_task(self.conn, "easy", tier="agent")
        hard = db.add_task(self.conn, "hard", tier="agent", priority=2)
        la = Fake("STATUS: INCOMPLETE")  # never finishes
        claude = Fake("STATUS: DONE\nCHECK: test -d .")
        self.night(18, hour=2, claude_agent=claude, local_agent=la).run()
        self.assertEqual(len(la.calls), 2)  # escalate_after
        self.assertIn("Playwright is installed.", la.calls[0][1])
        self.assertTrue(la.args[1].startswith("ses_") and "-" not in la.args[1])
        self.assertEqual(len(claude.calls), 2)  # the hard task, and the easy one after escalating
        self.assertTrue(db.get(self.conn, easy)["session"].startswith("claude_agent "))
        self.assertEqual([db.get(self.conn, i)["backend"] for i in (easy, hard)],
                         ["claude_agent", "claude_agent"])
        # By day, Claude's window is shut but the local agent runs.
        day = db.add_task(self.conn, "by day", tier="agent")
        self.night(18, hour=12, local_agent=Fake("STATUS: DONE\nCHECK: test -d .")).run()
        self.assertEqual(db.get(self.conn, day)["backend"], "local_agent")

    def local_agent_cfg(self, **more):
        self.agent_cfg()
        self.cfg["backends"]["local_agent"] = {"type": "command", "argv": ["x"],
                                               "session_args": ["--session", "ses_{session_hex}"],
                                               **more}
        self.cfg["roles"]["local_agent"] = "local_agent"

    def test_agent_out_of_time_continues_without_losing_an_attempt_or_the_backend(self):
        self.local_agent_cfg()
        ids = [db.add_task(self.conn, t, tier="agent") for t in ("slow", "b", "c", "d")]
        order = []
        def work(prompt, system):
            order.append("slow" if "Task:\nslow" in prompt else "other")
            if order[-1] == "slow":
                raise TimedOut("local_agent: timed out after 5400 s", Result("", 900, 30))
            return "STATUS: DONE\nCHECK: test -d ."
        la, claude = Fake(work), Fake("finished it\nSTATUS: DONE\nCHECK: test -d .")
        n = self.night(18, hour=2, local_agent=la, claude_agent=claude)
        stats = n.run()
        # The others ran before the slow task's second turn; then Claude's agent took it over.
        self.assertEqual(order, ["slow", "other", "other", "other", "slow"])
        self.assertIn("This continues your earlier work", la.calls[-1][0])
        self.assertIn("stopped before it finished: local_agent: timed out", la.calls[-1][0])
        t = db.get(self.conn, ids[0])
        self.assertEqual((t["status"], t["backend"], t["attempts"], t["timeouts"]),
                         ("done", "claude_agent", 0, 2))
        self.assertIn("Earlier attempts left their files", claude.calls[0][0])
        self.assertEqual((n.down, stats["done"], stats["failed"]), (set(), 4, 0))
        # Each timed-out run is in the ledger, so it counts towards max_runs_per_night.
        self.assertEqual(db.runs_since(self.conn, "local_agent", n.run_start), 5)
        pages.task(t, None)
        db.requeue(self.conn, ids[0])
        self.assertEqual(db.get(self.conn, ids[0])["timeouts"], 0)

    def test_agent_out_of_time_waits_for_the_next_run_and_fails_at_the_limit(self):
        self.local_agent_cfg()
        del self.cfg["backends"]["claude_agent"]  # nothing to escalate to
        tid = db.add_task(self.conn, "endless", tier="agent")
        def work(prompt, system):
            raise TimedOut("local_agent: timed out after 5400 s", Result(""))
        la = Fake(work)
        stats = self.night(18, hour=2, local_agent=la).run()
        t = db.get(self.conn, tid)
        self.assertEqual((len(la.calls), t["status"], t["timeouts"], stats["retried"]),
                         (2, "queued", 2, 2))  # two turns a run, then it is held
        stats = self.night(19, hour=2, local_agent=la).run()
        t = db.get(self.conn, tid)
        self.assertEqual((len(la.calls), t["status"], t["timeouts"], t["attempts"]),
                         (4, "failed", 4, 0))
        self.assertIn("4 times, the limit", t["last_error"])
        self.assertEqual(stats["failed"], 1)

    def test_agent_that_worked_then_failed_does_not_mark_its_backend_down(self):
        self.local_agent_cfg()
        del self.cfg["backends"]["claude_agent"]
        ids = [db.add_task(self.conn, t, tier="agent") for t in "abcd"]
        def work(prompt, system):
            raise SpentError("local_agent: exit 1: compaction.failed", Result("", 5000, 100))
        n = self.night(18, hour=2, local_agent=Fake(work))
        n.run()
        self.assertEqual([db.get(self.conn, i)["attempts"] for i in ids], [1, 1, 1, 1])
        self.assertEqual(n.down, set())
        # One that never got going (no tokens) is an outage, as before.
        def dead(prompt, system):
            raise SpentError("local_agent: exit 127: opencode: not found", Result(""))
        n = self.night(19, hour=2, local_agent=Fake(dead))
        n.run()
        self.assertEqual(n.down, {"local_agent"})

    def test_agent_session_that_cannot_go_on_is_replaced(self):
        self.local_agent_cfg(new_session_on=["Compaction"])
        del self.cfg["backends"]["claude_agent"]
        tid = db.add_task(self.conn, "x", tier="agent")
        db.update(self.conn, tid, session="local_agent 11111111-2222-3333-4444-555555555555",
                  attempts=1, last_error='local_agent: exit 1: Error: {"type": "compaction.failed"}')
        la = Fake("STATUS: DONE\nCHECK: test -d .")
        self.night(18, hour=2, local_agent=la).run()
        t = db.get(self.conn, tid)
        self.assertEqual(t["status"], "done")
        self.assertNotIn("1111", la.args[1])
        self.assertIsNotNone(la.calls[0][1])  # a new session gets the instructions again
        self.assertIn("Earlier attempts left their files", la.calls[0][0])

    def managed_cfg(self, *roles):
        self.local_agent_cfg()
        self.cfg["backends"]["codex"] = {"type": "command", "argv": ["x"]}
        for role in roles:
            self.cfg["roles"][role] = "codex"

    def test_manager_reads_local_agent_work_before_it_is_accepted(self):
        self.managed_cfg("agent_review")
        tid = db.add_task(self.conn, "build it", tier="agent", criteria="it has tests")
        verdicts = iter(["FAIL\nlogsum.py ignores --top", "PASS\nall there"])
        codex, la = Fake(lambda p, s: next(verdicts)), Fake("built\nSTATUS: DONE\nCHECK: test -d .")
        claude = Fake("STATUS: DONE\nCHECK: test -d .")
        stats = self.night(18, hour=2, local_agent=la, codex=codex, claude_agent=claude).run()
        t = db.get(self.conn, tid)
        self.assertEqual((stats["done"], t["backend"], t["attempts"]), (1, "local_agent", 1))
        self.assertEqual(codex.cwd, os.path.join(self.tmp, "work", str(tid)))
        self.assertIn("checking work", codex.calls[0][1])
        for part in ("build it", "it has tests", "built", "`test -d .` exited 0"):
            self.assertIn(part, codex.calls[0][0])
        # The agent's second run was told what the reviewer found.
        self.assertIn("rejected by the reviewer (codex)", la.calls[1][0])
        self.assertIn("logsum.py ignores --top", la.calls[1][0])
        self.assertIn("## Review (codex)\n\nPASS", open(t["result_path"]).read())
        # Claude's agent is the stronger model: nobody reviews it.
        hard = db.add_task(self.conn, "hard", tier="agent", priority=1)
        self.night(18, hour=2, local_agent=la, codex=codex, claude_agent=claude).run()
        self.assertEqual((db.get(self.conn, hard)["backend"], len(codex.calls)),
                         ("claude_agent", 2))

    def test_unavailable_required_manager_leaves_verified_work_pending(self):
        self.managed_cfg("agent_review", "agent_plan", "agent_handoff")
        del self.cfg["backends"]["claude_agent"]
        bad = db.add_task(self.conn, "bad", tier="agent")
        codex = Fake(fail=99)  # out of quota: every call fails
        replies = iter(["STATUS: DONE\nCHECK: false", "STATUS: DONE\nCHECK: test -d ."])
        la = Fake(lambda p, s: next(replies))
        n = self.night(18, hour=2, local_agent=la, codex=codex)
        stats = n.run()
        self.assertEqual((stats["done"], db.get(self.conn, bad)["attempts"]), (0, 2))
        self.assertEqual(n.down, {"codex"})  # after three failures it is left alone
        self.assertNotIn("Review", open(db.get(self.conn, bad)["result_path"]).read())

    def test_manager_that_hangs_is_not_asked_again_in_the_run(self):
        self.managed_cfg("agent_review")
        del self.cfg["backends"]["claude_agent"]
        ids = [db.add_task(self.conn, t, tier="agent") for t in "abc"]
        def hang(prompt, system):
            raise TimedOut("codex: timed out after 300 s", Result(""))
        codex = Fake(hang)
        n = self.night(18, hour=2, local_agent=Fake("STATUS: DONE\nCHECK: test -d ."), codex=codex)
        self.assertEqual((n.run()["done"], len(codex.calls), n.down), (0, 1, {"codex"}))

    def test_manager_leaves_a_note_for_the_run_after_one_that_stopped(self):
        self.managed_cfg("agent_handoff")
        del self.cfg["backends"]["claude_agent"]
        tid = db.add_task(self.conn, "long job", tier="agent")
        def work(prompt, system):
            if len(la.calls) == 1:
                raise TimedOut("local_agent: timed out after 5400 s",
                               Result("wrote inv.py, now running the tests again", 900, 30))
            return "STATUS: DONE\nCHECK: test -d ."
        la, codex = Fake(work), Fake("inv.py is finished. Run the tests once, then report.")
        self.night(18, hour=2, local_agent=la, codex=codex).run()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")
        self.assertEqual(len(codex.calls), 1)
        self.assertIn("stopped before", codex.calls[0][1])
        for part in ("long job", "timed out after 5400 s", "now running the tests again"):
            self.assertIn(part, codex.calls[0][0])
        self.assertIn("This continues your earlier work", la.calls[1][0])
        self.assertIn("left you this note:\ninv.py is finished.", la.calls[1][0])
        self.assertCountEqual(os.listdir(os.path.join(self.tmp, "work")),
                              [str(tid), f"{tid}.session.log"])  # handoff note used up
        # A run that printed nothing before it stopped is handed over too; one that never
        # started (no tokens, not a timeout) is not.
        quiet = db.add_task(self.conn, "quiet job", tier="agent")
        errors = iter([TimedOut("local_agent: timed out after 5400 s", Result("", 900, 3)),
                       SpentError("local_agent: exit 127: opencode: not found", Result(""))])
        def stop(prompt, system):
            if e := next(errors, None):
                raise e
            return "STATUS: DONE\nCHECK: test -d ."
        self.night(19, hour=2, local_agent=Fake(stop), codex=codex).run()
        self.assertEqual(len(codex.calls), 2)
        self.assertIn("printed:\n(nothing)", codex.calls[1][0])
        self.night(20, hour=2, local_agent=Fake(stop), codex=codex).run()
        self.assertEqual((db.get(self.conn, quiet)["status"], len(codex.calls)), ("done", 2))

    def test_manager_plans_once_and_its_conditions_reach_the_review(self):
        self.managed_cfg("agent_plan", "agent_review")
        del self.cfg["backends"]["claude_agent"]
        tid = db.add_task(self.conn, "make a tool", tier="agent")
        def manager(prompt, system):
            if "planning" in system:
                return "1. write tool.py\nDone when:\n- tool.py prints 42"
            return "FAIL\nprints 41" if sum("checking" in s for _, s in codex.calls) == 1 else "PASS"
        codex, la = Fake(manager), Fake("STATUS: DONE\nCHECK: test -d .")
        self.night(18, hour=2, local_agent=la, codex=codex).run()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")
        kinds = ["plan" if "planning" in s else "review" for _, s in codex.calls]
        self.assertEqual(kinds, ["plan", "review", "review"])  # the retry reused the plan
        self.assertIn("A plan to follow, written for this task:\n1. write tool.py", la.calls[0][0])
        self.assertIn("1. write tool.py", la.calls[1][0])
        self.assertIn("Done when:\n- tool.py prints 42", codex.calls[1][0])
        roles = [r[0] for r in self.conn.execute(
            "SELECT role FROM spend WHERE backend='codex' ORDER BY rowid")]
        self.assertEqual(roles, ["plan", "review", "review"])

    def test_reviewer_that_fails_is_stood_in_for(self):
        self.cfg["backends"]["codex"] = {"type": "command", "argv": ["x"]}
        tid = db.add_task(self.conn, "summarise logs")
        local = Fake(lambda p, s: "PASS" if "reviewing" in s else "answer")
        self.night(5, hour=12, local=local, codex=Fake(fail=1)).run()
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["attempts"]), ("done", 0))
        self.assertIn("## Review (local)", open(t["result_path"]).read())

    def test_stand_in_reviews_and_manages_when_the_one_named_cannot(self):
        self.managed_cfg("agent_review", "agent_handoff")
        del self.cfg["backends"]["claude_agent"]
        self.cfg["backends"]["cmd_review"] = {"type": "command", "argv": ["x"]}
        self.cfg["roles"]["stand_in"] = "cmd_review"
        agent = db.add_task(self.conn, "build it", tier="agent")
        verdicts = iter(["FAIL\nno tests", "PASS"])
        spare, la = Fake(lambda p, s: next(verdicts)), Fake("STATUS: DONE\nCHECK: test -d .")
        n = self.night(18, hour=2, local_agent=la, codex=Fake(fail=99), cmd_review=spare)
        n.run()
        t = db.get(self.conn, agent)
        self.assertEqual((t["status"], t["attempts"], len(spare.calls)), ("done", 1, 2))
        self.assertEqual(spare.cwd, os.path.join(self.tmp, "work", str(agent)))
        self.assertIn("rejected by the reviewer (cmd_review)", la.calls[1][0])
        self.assertIn("## Review (cmd_review)\n\nPASS", open(t["result_path"]).read())
        # an answer's reviewer: codex is out of runs, so the stand-in reads it, not the local model
        self.cfg["backends"]["codex"]["max_runs_per_night"] = 0
        tid = db.add_task(self.conn, "summarise logs")
        local, spare = Fake("answer"), Fake("PASS")
        self.night(5, hour=12, local=local, codex=Fake("PASS"), cmd_review=spare).run()
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], len(spare.calls), len(local.calls)), ("done", 1, 1))
        self.assertIn("## Review (cmd_review)", open(t["result_path"]).read())
        # when the stand-in fails too, an answer falls to the local reviewer and an agent's
        # work stays pending until a manager can give a verdict
        tid = db.add_task(self.conn, "summarise more logs")
        other = db.add_task(self.conn, "build another", tier="agent")
        local = Fake(lambda p, s: "PASS" if "reviewing" in s else "answer")
        self.night(6, hour=2, local=local, local_agent=Fake("STATUS: DONE\nCHECK: test -d ."),
                   codex=Fake("PASS"), cmd_review=Fake(fail=99)).run()
        self.assertIn("## Review (local)", open(db.get(self.conn, tid)["result_path"]).read())
        t = db.get(self.conn, other)
        self.assertEqual((t["status"], t["attempts"]), ("queued", 1))
        self.assertNotIn("## Review", open(t["result_path"]).read())
        # a manager role that isn't set stays off: the stand-in doesn't take it up
        self.cfg["roles"]["agent_review"] = ""
        quiet = db.add_task(self.conn, "build a third", tier="agent")
        spare = Fake("PASS")
        self.night(21, hour=2, local_agent=Fake("STATUS: DONE\nCHECK: test -d ."), cmd_review=spare).run()
        self.assertEqual((db.get(self.conn, quiet)["status"], len(spare.calls)), ("done", 0))

    def test_roles_that_list_several_backends_use_the_first_that_can_run(self):
        self.managed_cfg("agent_review")
        for name in ("gemini", "gemini_agent"):
            self.cfg["backends"][name] = {"type": "command", "argv": ["x"]}
        self.cfg["backends"]["claude_agent"]["window"] = [1, 7]
        self.cfg["roles"].update(agent=["claude_agent", "gemini_agent"], frontier_sub=["claude_cli", "gemini"],
                                 agent_review=["codex", "gemini"], second_opinion=["codex", "gemini"])
        # a hard agent task at noon: Claude's agent is outside its hours, so Gemini's takes it
        hard = db.add_task(self.conn, "hard", tier="agent", priority=1)
        ga, ca = Fake("STATUS: DONE\nCHECK: test -d ."), Fake("STATUS: DONE\nCHECK: test -d .")
        self.night(18, hour=12, local_agent=Fake("x"), gemini_agent=ga, claude_agent=ca).run()
        self.assertEqual((db.get(self.conn, hard)["backend"], len(ca.calls)), ("gemini_agent", 0))
        # at night Claude's agent is first again
        hard = db.add_task(self.conn, "hard too", tier="agent", priority=1)
        self.night(19, hour=2, local_agent=Fake("x"), gemini_agent=ga, claude_agent=ca).run()
        self.assertEqual(db.get(self.conn, hard)["backend"], "claude_agent")
        # the local agent's work: Codex fails, so the next reviewer in the list reads it
        easy = db.add_task(self.conn, "easy", tier="agent")
        gem = Fake("PASS")
        self.night(20, hour=2, local_agent=Fake("STATUS: DONE\nCHECK: test -d ."), codex=Fake(fail=99),
                   gemini=gem, claude_agent=ca).run()
        self.assertIn("## Review (gemini)", open(db.get(self.conn, easy)["result_path"]).read())
        # a frontier answer with no API allowance and no Claude subscription backend running
        self.cfg["budget"]["monthly_credit_usd"] = 0
        tid = db.add_task(self.conn, "think hard", tier="frontier")
        gem = Fake("an answer")
        self.night(21, hour=12, local=Fake("x"), gemini=gem).run()
        self.assertEqual((db.get(self.conn, tid)["backend"], len(gem.calls)), ("gemini", 1))
        with self.assertRaisesRegex(ValueError, "roles.local must be a backend's name$"):
            path = os.path.join(self.tmp, "bad.toml")
            open(path, "w").write('[roles]\nlocal = ["a", "b"]\n')
            config.load(path)

    def test_backend_that_names_its_own_sessions_continues_the_workspace(self):
        self.local_agent_cfg()
        del self.cfg["backends"]["claude_agent"]
        self.cfg["backends"]["local_agent"].update(session_args=[], resume_args=["--continue"])
        tid = db.add_task(self.conn, "build it", tier="agent")
        replies = iter(["STATUS: DONE\nCHECK: false", "STATUS: DONE\nCHECK: test -d ."])
        seen = []
        la = Fake(lambda p, s: (seen.append(la.args), next(replies))[1])
        self.night(18, hour=2, local_agent=la).run()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")
        self.assertEqual(seen, [[], ["--continue"]])

    def test_agy_json_output(self):
        ok = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": " PASS\n",
                         "duration_seconds": 3, "num_turns": 2, "usage": {
                             "input_tokens": 900, "output_tokens": 40, "thinking_tokens": 60,
                             "cache_read_tokens": 100, "total_tokens": 1100}})
        r = backends.parse_output("agy-json", ok)
        self.assertEqual((r.text, r.tokens_in, r.tokens_out, r.error), ("PASS", 1000, 100, ""))
        bad = ("Authentication required. Please visit the URL to log in:\n  https://x\n"
               + json.dumps({"conversation_id": "", "status": "ERROR", "response": "",
                             "error": "authentication failed or timed out", "usage": {}}))
        r = backends.parse_output("agy-json", bad)
        self.assertEqual(r.error, "ERROR: authentication failed or timed out")
        self.assertEqual(backends.parse_output("agy-json", "not json").text, "not json")
        with tempfile.TemporaryDirectory() as d:  # it exits 0 on those, so the output decides
            c = backends.Command("gemini", {"argv": ["sh", "-c", "cat >/dev/null; echo '" + bad.splitlines()[-1] + "'"],
                                            "output": "agy-json"})
            with self.assertRaisesRegex(BackendError, "gemini: ERROR: authentication failed"):
                c.run("hi", cwd=d)

    def test_codex_json_output(self):
        out = "\n".join(json.dumps(e) for e in (
            {"type": "thread.started", "thread_id": "t"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Reading."}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "FAIL\nwhy"}},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80,
                                                 "output_tokens": 7}}))
        r = backends.parse_output("codex-json", out)
        self.assertEqual((r.text, r.tokens_in, r.tokens_out), ("FAIL\nwhy", 100, 7))
        r = backends.parse_output("codex-json", json.dumps(
            {"type": "turn.failed", "error": {"message": "usage limit reached"}}))
        self.assertEqual(r.text, "Error: usage limit reached")

    def test_cmd_json_output(self):
        out = "\n".join(json.dumps(e) for e in (
            {"type": "event", "event": {"type": "run_start", "sessionId": "s"}},
            {"type": "event", "event": {"type": "model_request_start", "model": "m"}},
            {"type": "result", "subtype": "success", "finalText": "done\nSTATUS: DONE", "usage": {
                "inputTokens": 100, "outputTokens": 9, "cacheReadTokens": 50, "cacheWriteTokens": 5}}))
        r = backends.parse_output("cmd-json", out)
        self.assertEqual((r.text, r.tokens_in, r.tokens_out), ("done\nSTATUS: DONE", 100, 9))
        cut = "\n".join(json.dumps({"type": "event", "event": e}) for e in (
            {"type": "text_delta", "delta": "Reading"}, {"type": "text_delta", "delta": " the files."},
            {"type": "message_end"}, {"type": "text_delta", "delta": "Now the tests"}))
        self.assertEqual(backends.parse_output("cmd-json", cut).text, "Reading the files.\n\nNow the tests")
        out = "\n".join(json.dumps(e) for e in (
            {"type": "event", "event": {"type": "run_error", "error": {"message": "401: key expired"}}},
            {"type": "result", "subtype": "error", "finalText": "", "usage": {},
             "error": "Error: Authentication failed."}))
        r = backends.parse_output("cmd-json", out)
        self.assertEqual(r.text, "Error: 401: key expired\n\nError: Authentication failed.")

    def test_passed(self):
        self.assertTrue(passed("PASS\nok") and passed("\n pass") and passed("`PASS`"))
        self.assertFalse(passed("Looks fine to me."))
        for review in ("FAIL: nope", "**FAIL**\nmissing tests", "## Verdict: FAIL",
                       "**Verdict:** FAIL", "Here is my review.\nIt FAILS the second check.",
                       "> FAIL"):
            self.assertFalse(passed(review), review)

    def test_conserve_mode_reviews_local_work_locally(self):
        tid = db.add_task(self.conn, "summarise logs")
        reviews = []
        def reply(prompt, system):
            if "reviewing" not in system:
                return "answer"
            reviews.append(prompt)
            return "FAIL\nno numbers" if len(reviews) == 1 else "PASS"
        local = Fake(reply)
        stats = self.night(5, hour=12, local=local).run()
        self.assertEqual(stats["done"], 1)
        systems = [s for _, s in local.calls]
        self.assertEqual(sum("reviewing" in s for s in systems), 2)  # rejected once, then passed
        self.assertIn("no numbers", local.calls[2][0])  # the retry carried the feedback
        t = db.get(self.conn, tid)
        self.assertEqual((t["attempts"], t["feedback"]), (1, None))  # cleared once it was done
        self.assertEqual(len(self.fakes["claude_api"].calls), 0)

    def test_local_review_role_picks_the_reviewer(self):
        self.cfg["backends"]["qwen"] = {"type": "openai_compat"}
        self.cfg["roles"]["local_review"] = "qwen"
        db.add_task(self.conn, "summarise logs")
        qwen = Fake("PASS")
        self.night(5, hour=12, qwen=qwen).run()
        self.assertEqual(len(qwen.calls), 1)
        self.assertIn("reviewing", qwen.calls[0][1])
        self.assertEqual(len(self.fakes["local"].calls), 1)

    def test_criteria_reach_the_executor_and_reviewer(self):
        db.add_task(self.conn, "write a script", criteria="it prints the total")
        self.night(5, hour=12).run()
        execute, review = self.fakes["local"].calls
        self.assertIn("done only when:\nit prints the total", execute[0])
        self.assertIn("Done when:\nit prints the total", review[0])

    def test_planner_writes_criteria_when_there_are_none(self):
        self.assertEqual(plan_criteria("1. a\n2. b\n\n**Done when:**\n- it runs\n- it's fast"),
                         "- it runs\n- it's fast")
        self.assertEqual(plan_criteria("## Done when: tests pass"), "tests pass")
        self.assertEqual(plan_criteria("1. just a plan"), "")
        db.add_task(self.conn, "write a script")
        api = Fake(lambda p, s: "1. do it\nDone when:\n- exits 0" if "planning" in s else "PASS",
                   usd=0.1)
        self.night(18, hour=12, claude_api=api).run()
        self.assertIn("Done when:\n- exits 0\n\nResult:", api.calls[1][0])

class ScheduleTests(Base):
    def clock(self, day, hour, minute=0):
        self.t = datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)
        return lambda: self.t

    def night_at(self, day, hour, minute=0, **fakes):
        self.fakes = {"local": Fake(lambda p, s: "PASS" if s and "reviewing" in s else "local answer"), "claude_api": Fake("PASS\nfine", usd=0.5),
                      "claude_cli": Fake("cli answer"), **fakes}
        return Night(self.cfg, self.conn, self.fakes, now_fn=self.clock(day, hour, minute),
                     log=lambda *_: None)

    def test_parse_at(self):
        now = datetime(2026, 11, 12, 0, 45, tzinfo=timezone.utc)
        self.assertEqual(when.parse_at("01:30", now), now.replace(hour=1, minute=30))
        self.assertEqual(when.parse_at("12:15am", now), datetime(2026, 11, 13, 0, 15, tzinfo=timezone.utc))
        self.assertEqual(when.parse_at("2 pm", now).hour, 14)
        self.assertEqual(when.parse_at("12pm", now).hour, 12)
        self.assertEqual(when.parse_at("2026-11-20 7:05", now), datetime(2026, 11, 20, 7, 5, tzinfo=timezone.utc))
        for bad in ("5", "25:00", "13pm", "tomorrow"):
            with self.assertRaises(ValueError):
                when.parse_at(bad, now)

    def test_clock_requires_a_complete_suffix(self):
        now = datetime(2026, 12, 17, 0, 45, tzinfo=timezone.utc)
        self.assertEqual(when.parse_at(" 2 P.M. ", now), now.replace(hour=14, minute=0))
        self.assertEqual(when.parse_at("2026-12-18T12:30a.m.", now),
                         now.replace(day=18, hour=0, minute=30))
        for bad in ("4p", "1:30 m", "1:15 a.m", "1:15pm.", "12:00.", "2026-12-18 7m"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                when.parse_at(bad, now)

    def test_scheduled_task_waits_and_due_run_ignores_the_rest(self):
        plain = db.add_task(self.conn, "plain")
        timed = db.add_task(self.conn, "timed", run_after="2026-11-05T02:00:00Z")
        stats = self.night_at(5, 1).run()
        self.assertEqual((stats["done"], db.get(self.conn, timed)["status"]), (1, "queued"))
        later = db.add_task(self.conn, "plain, added later")
        stats = self.night_at(5, 2, 1).run(due_only=True)
        self.assertEqual(stats["done"], 1)
        self.assertEqual([db.get(self.conn, i)["status"] for i in (plain, timed, later)],
                         ["done", "done", "queued"])

    def test_due_tasks_go_first(self):
        db.add_task(self.conn, "urgent but plain", priority=1)
        timed = db.add_task(self.conn, "timed", priority=9, run_after="2026-11-05T02:00:00Z")
        n = self.night_at(5, 3)
        n.run(max_tasks=1)
        self.assertEqual(db.get(self.conn, timed)["status"], "done")

    def test_error_pushes_scheduled_task_back(self):
        tid = db.add_task(self.conn, "timed", tier="local", run_after="2026-11-05T02:00:00Z")
        self.night_at(5, 2, 5, local=Fake(fail=1)).run(due_only=True)
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["attempts"], t["run_after"]), ("queued", 1, "2026-11-05T02:35:00Z"))

    def test_nightly_cap_is_shared_by_runs_on_the_same_day(self):
        self.cfg["budget"]["per_night_cap_usd"] = 1.0
        for i in range(3):
            db.add_task(self.conn, f"t{i}", tier="frontier")
        api = Fake("answer", usd=0.6)
        self.night_at(18, 12, claude_api=api).run(max_tasks=1)
        stats = self.night_at(18, 15, claude_api=api).run()
        self.assertEqual((stats["done"], stats["skipped"]), (1, 1))

    def test_cli_add_at_and_list(self):
        path = os.path.join(self.tmp, "c.toml")
        open(path, "w").write(f'[paths]\ndb = "{self.tmp}/q.db"\nresults = "{self.tmp}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["-c", path, "add", "--at", "03:15", "scheduled thing"]), 0)
            cli.main(["-c", path, "list"])
        self.assertRegex(out.getvalue(), r"queued #1 for \w{3} 03:15\n#1 .* @\w{3} 03:15 scheduled thing")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["-c", path, "add", "--at", "later", "x"]), 2)

class ChangeTests(Base):
    def test_edit_cancel_requeue_rules(self):
        tid = db.add_task(self.conn, "first draft")
        db.change(self.conn, tid, prompt="  second draft ", tier="agent", priority=2)
        t = db.get(self.conn, tid)
        self.assertEqual((t["prompt"], t["tier"], t["priority"]), ("second draft", "agent", 2))
        with self.assertRaises(ValueError):
            db.change(self.conn, tid, tier="psychic")
        with self.assertRaises(ValueError):
            db.change(self.conn, tid, priority=0)
        with self.assertRaises(LookupError):
            db.cancel(self.conn, 99)
        db.cancel(self.conn, tid)
        self.assertEqual(db.get(self.conn, tid)["status"], "cancelled")
        self.assertIsNone(db.next_task(self.conn))
        db.requeue(self.conn, tid)
        self.assertEqual(db.get(self.conn, tid)["status"], "queued")
        db.update(self.conn, tid, status="running")
        for change in (lambda: db.cancel(self.conn, tid), lambda: db.requeue(self.conn, tid),
                       lambda: db.change(self.conn, tid, prompt="x")):
            with self.assertRaisesRegex(ValueError, "is running"):
                change()

    def test_task_cancelled_after_being_picked_is_not_run(self):
        tid = db.add_task(self.conn, "picked then cancelled")
        n = self.night(5, hour=12)
        task = db.next_task(self.conn)
        db.cancel(self.conn, tid)
        self.assertEqual(n.process(task), "skipped")
        self.assertEqual(self.fakes["local"].calls, [])
        self.assertEqual(db.get(self.conn, tid)["status"], "cancelled")

    def test_cli_edit_cancel_retry(self):
        path = os.path.join(self.tmp, "c.toml")
        open(path, "w").write(f'[paths]\ndb = "{self.tmp}/q.db"\nresults = "{self.tmp}"\n')
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cli.main(["-c", path, "add", "--at", "03:15", "scheduled thing"])
            cli.main(["-c", path, "add", "--done-when", " the tests pass ", "other"])
            self.assertEqual(cli.main(["-c", path, "edit", "1", "-t", "agent", "-p", "1",
                                       "--prompt", "new words", "--tonight",
                                       "--done-when", "a screenshot exists"]), 0)
            self.assertEqual(cli.main(["-c", path, "edit", "2", "--now"]), 0)
            self.assertEqual(cli.main(["-c", path, "edit", "2"]), 2)
            self.assertEqual(cli.main(["-c", path, "cancel", "1", "2"]), 0)
            self.assertEqual(cli.main(["-c", path, "cancel", "7"]), 1)
            self.assertEqual(cli.main(["-c", path, "retry", "2"]), 0)
        conn = db.connect(f"{self.tmp}/q.db")
        one, two = db.get(conn, 1), db.get(conn, 2)
        self.assertEqual((one["status"], one["tier"], one["priority"], one["prompt"], one["run_after"]),
                         ("cancelled", "agent", 1, "new words", None))
        self.assertEqual(two["status"], "queued")
        self.assertIsNotNone(two["run_after"])
        self.assertEqual((one["criteria"], two["criteria"]), ("a screenshot exists", "the tests pass"))
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["-c", path, "edit", "2", "--done-when", ""])
        self.assertIsNone(db.get(conn, 2)["criteria"])
        self.assertIn("no task #7", err.getvalue())
        self.assertIn("cancelled #2", out.getvalue())

class MiscTests(Base):
    def test_command_backend_arg_and_stdin(self):
        self.assertEqual(Command("e", {"argv": ["echo", "{prompt}"]}).run("hi; rm -rf /").text, "hi; rm -rf /")
        self.assertEqual(Command("c", {"argv": ["cat"]}).run("via stdin", "sys").text, "sys\n\nvia stdin")
        with self.assertRaises(BackendError):
            Command("f", {"argv": ["false"]}).run("x")
        with self.assertRaisesRegex(BackendError, "exit 1: Error: Reached max turns"):
            Command("m", {"argv": ["sh", "-c", "echo 'Error: Reached max turns (200)'; exit 1"]}).run("x")
        self.assertEqual(Command("a", {"argv": ["echo"]}).run("x", args=["--session", "s"]).text,
                         "--session s")  # prompt on stdin, args after argv

    def test_command_backend_drops_api_key(self):
        sh = ["sh", "-c", 'echo "${ANTHROPIC_API_KEY:-unset} ${ELVES_KEEP:-unset}"']
        with mock.patch.dict(os.environ, ANTHROPIC_API_KEY="sk-test", ELVES_KEEP="kept",
                             ELVES_TOKEN="t"):
            self.assertEqual(Command("c", {"argv": sh}).run("x").text, "unset kept")
            self.assertEqual(Command("c", {"argv": sh, "env_unset": []}).run("x").text, "sk-test kept")
            tok = Command("c", {"argv": ["sh", "-c", 'echo "${ELVES_TOKEN:-unset}"']})
            self.assertEqual(tok.run("x").text, "unset")

    def test_command_backend_env_with_workspace(self):
        c = Command("c", {"argv": ["sh", "-c", 'echo "$UV_CACHE_DIR|${PLAIN:-}"'],
                          "env": {"UV_CACHE_DIR": "{cwd}/.cache/uv", "PLAIN": "yes"}})
        self.assertEqual(c.run("x", cwd=self.tmp).text, f"{self.tmp}/.cache/uv|yes")
        with mock.patch.dict(os.environ, {"UV_CACHE_DIR": "outer"}):
            self.assertEqual(c.run("x").text, "outer|yes")  # no workspace: {cwd} entries skipped

    def test_command_backend_cwd_and_timeout_kills_children(self):
        self.assertEqual(Command("p", {"argv": ["pwd"]}).run("x", cwd=self.tmp).text,
                         os.path.realpath(self.tmp))
        mark = os.path.join(self.tmp, "mark")
        slow = Command("s", {"argv": ["sh", "-c", f"(sleep 1; touch {mark}) & sleep 10"],
                             "timeout": 0.3})
        with self.assertRaises(TimedOut) as e:
            slow.run("x")
        self.assertEqual(str(e.exception), "s: timed out after 0.3 s")
        time.sleep(1.5)
        self.assertFalse(os.path.exists(mark))  # the background child was killed too
        said = Command("s", {"argv": ["sh", "-c", "echo partial; exec sleep 10"], "timeout": 0.3})
        with self.assertRaises(TimedOut) as e:
            said.run("x")
        self.assertEqual(e.exception.result.text, "partial")  # what it printed is kept

    def test_contract_parsing(self):
        from elves import verify
        self.assertEqual(verify.contract("did it\n\n**STATUS:** DONE\nCHECK: `npm test`"),
                         ("DONE", "npm test"))
        self.assertEqual(verify.contract("STATUS: INCOMPLETE\nCHECK: none."), ("INCOMPLETE", ""))
        self.assertEqual(verify.contract("- STATUS: done\n- CHECK: sh check.sh"), ("DONE", "sh check.sh"))
        self.assertEqual(verify.contract("just a summary"), (None, None))
        self.assertEqual(verify.contract("STATUS: DONE"), ("DONE", None))

    def test_literal_pipeline_must_actually_compare_a_file(self):
        from pathlib import Path
        from elves import verify
        for check in ("echo ok", "printf 'ok | cmp -s - file'", "echo ok # | cmp - file",
                      "echo ok || cmp - file", "echo ok | cmp - file || true", "printf ok | cat"):
            self.assertTrue(verify.ineffective(check), check)
        self.assertFalse(verify.ineffective("echo ok | diff -u - output.txt"))
        if not os.path.exists(verify.SANDBOX):
            self.skipTest("needs macOS sandbox-exec")
        work = Path(self.tmp)
        target = work / "night-elves-soak" / "soak.txt"
        target.parent.mkdir()
        reply = "STATUS: DONE\nCHECK: printf 'Night Elves browser soak 59\\n' | cmp -s - night-elves-soak/soak.txt"
        for text, expected in (("Night Elves browser soak 59\n", True), ("wrong\n", False)):
            target.write_text(text)
            ok, note, _ = self.night(3)._verify("local", work, reply)
            self.assertEqual(ok, expected, note)

    def test_check_sandbox(self):
        from elves import verify
        if not os.path.exists(verify.SANDBOX):
            self.skipTest("needs macOS sandbox-exec")
        work = os.path.join(self.tmp, "w")
        os.makedirs(work)
        secret = os.path.join(self.tmp, "secret")
        open(secret, "w").write("s3cret")
        def run(cmd, timeout=20):
            return verify.run_check(cmd, work, dict(os.environ), timeout, [secret])
        self.assertEqual(run("echo hi > f && cat f"), (0, "hi"))
        code, out = run(f"cat {secret}")
        self.assertNotEqual(code, 0)
        self.assertNotIn("s3cret", out)
        outside = os.path.join(os.path.expanduser("~"), f".elves-test-{os.getpid()}")
        self.assertNotEqual(run(f"touch {outside}")[0], 0)  # (temp folders are writable)
        self.assertFalse(os.path.exists(outside))
        self.assertNotEqual(run("sh -c 'sudo -n true'")[0], 0)
        self.assertNotEqual(run("curl -s -m 5 https://example.com")[0], 0)
        code, out = run("python3 -c \"import socket,threading;s=socket.socket();s.bind(('127.0.0.1',0));"
                        "s.listen();socket.create_connection(s.getsockname()).close();print('local ok')\"")
        self.assertEqual((code, out), (0, "local ok"))
        mark = os.path.join(work, "mark")
        start = time.monotonic()
        self.assertEqual(run(f"(sleep 2; touch {mark}) & sleep 30", timeout=0.5)[0], None)
        self.assertLess(time.monotonic() - start, 10)
        time.sleep(2.5)
        self.assertFalse(os.path.exists(mark))  # what it left running was killed

    def test_notify_failure_does_not_raise(self):
        self.cfg["notify"] = {"argv": ["sleep", "5"], "timeout": 0.2}
        notify.send(self.cfg, "digest")  # timeout is reported, not raised
        self.cfg["notify"] = {"argv": ["/nonexistent/notifier", "{text}"]}
        notify.send(self.cfg, "digest")
        self.assertTrue(any(f.startswith("digest-") for f in os.listdir(self.tmp)))

    def test_parse_inline(self):
        self.assertEqual(web.parse_inline("! opus: fix it"), ("fix it", 1, "frontier", None, []))
        self.assertEqual(web.parse_inline("plain"), ("plain", 5, "auto", None, []))
        self.assertEqual(web.parse_inline("Agent: fetch it"), ("fetch it", 5, "agent", None, []))
        self.assertEqual(web.parse_inline("at 1:30am agent: capture"), ("capture", 5, "agent", "1:30am", []))
        self.assertEqual(web.parse_inline("agent: At 2 PM CST, scan it"), ("scan it", 5, "agent", "2 PM", []))
        self.assertEqual(web.parse_inline("! at 01:30: do it"), ("do it", 1, "auto", "01:30", []))
        self.assertEqual(web.parse_inline("At 5 companies, compare"), ("At 5 companies, compare", 5, "auto", None, []))
        self.assertEqual(web.parse_inline("at 1:30 make tea"), ("make tea", 5, "auto", "1:30", []))
        self.assertEqual(web.parse_inline("from #9: build it"), ("build it", 5, "auto", None, [9]))
        self.assertEqual(web.parse_inline("agent: from #9, #12 and #9 build"),
                         ("build", 5, "agent", None, [9, 12]))
        self.assertEqual(web.parse_inline("From the top, again"), ("From the top, again", 5, "auto", None, []))

    def test_inline_time_preserves_prompt_words(self):
        for prompt in ("a quick audit", "P vs NP summary", "M is the column to check"):
            with self.subTest(prompt=prompt):
                self.assertEqual(web.parse_inline("at 1:30 " + prompt),
                                 (prompt, 5, "auto", "1:30", []))
        self.assertEqual(web.parse_inline("At 2 p.m. CT, agent: count"),
                         ("count", 5, "agent", "2 p.m.", []))

    def test_web_intake(self):
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        self.cfg["web"]["sms_allow"] = ["+15550001111"]
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg, "s3cret-token-123456"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        def post(path, data, headers):
            req = urllib.request.Request(base + path, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        js = {"Content-Type": "application/json"}
        body = json.dumps({"prompt": "from web", "priority": 2}).encode()
        self.assertEqual(post("/tasks", body, js)[0], 401)
        self.assertEqual(post("/tasks", body, {**js, "Authorization": "Bearer s3cret-token-123456"})[0], 201)
        self.assertEqual(post("/tasks", b"{}", {**js, "Authorization": "Bearer s3cret-token-123456"})[0], 400)
        shorthand = json.dumps({"prompt": "agent: run it", "at": "2026-12-01 01:30"}).encode()
        code, text = post("/tasks", shorthand, {**js, "Authorization": "Bearer s3cret-token-123456"})
        self.assertEqual(code, 201)
        self.assertTrue(json.loads(text)["message"].startswith("Queued #2 for "))
        bad = json.dumps({"prompt": "x", "at": "soonish"}).encode()
        self.assertEqual(post("/tasks", bad, {**js, "Authorization": "Bearer s3cret-token-123456"})[0], 400)
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        self.assertEqual(post("/sms?key=s3cret-token-123456", b"From=%2B19990000000&Body=hi", form)[0], 401)
        code, text = post("/sms?key=s3cret-token-123456", b"From=%2B15550001111&Body=%21urgent", form)
        self.assertEqual(code, 200)
        self.assertIn("Queued #3", text)
        srv.shutdown()
        rows = db.list_tasks(db.connect(self.cfg["paths"]["db"]))
        self.assertIsNotNone(rows[1]["run_after"])
        self.assertEqual([(r["source"], r["priority"], r["tier"], r["prompt"]) for r in rows],
                         [("sms", 1, "auto", "urgent"), ("web", 5, "agent", "run it"),
                          ("web", 2, "auto", "from web")])

    def test_phone_pages(self):
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        conn = db.connect(self.cfg["paths"]["db"])
        done = db.add_task(conn, "finished <b>thing</b>")
        res = os.path.join(self.tmp, f"{done}.md")
        open(res, "w").write("# the answer <script>")
        db.update(conn, done, status="done", result_path=res)
        db.update(conn, db.add_task(conn, "elsewhere"), status="done", result_path="/etc/hosts")
        waiting = db.add_task(conn, "waiting one", run_after="2030-01-01T07:30:00Z")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg, "s3cret-token-123456"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        def call(path, data=None, headers=None):
            req = urllib.request.Request(base + path, data=data, headers=headers or {})
            try:
                with opener.open(req) as r:
                    return r.status, r.read().decode(errors="replace"), r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode(), e.headers
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        self.assertIn("Sign in", call("/")[1])
        code, _, h = call("/apple-touch-icon.png")
        self.assertEqual((code, h["Content-Type"]), (200, "image/png"))
        self.assertEqual(call("/login", b"token=wrong", form)[0], 401)
        code, _, h = call("/login", b"token=s3cret-token-123456", form)
        self.assertEqual(code, 303)
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", h["Set-Cookie"])
        self.assertIn("SameSite=Strict", h["Set-Cookie"])
        self.assertNotIn("s3cret", cookie)
        me = {"Cookie": cookie}
        code, page, h = call("/", headers=me)
        self.assertEqual(code, 200)
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        self.assertIn("finished &lt;b&gt;thing&lt;/b&gt;", page)
        self.assertIn(f"href=/t/{waiting}", page)
        self.assertIn(f"id=tierhelp>{html.escape(pages.TIER_HELP['auto'])}<", page)
        page = call(f"/t/{done}", headers=me)[1]
        self.assertIn("<h1>the answer &lt;script&gt;</h1>", page)
        self.assertIn("# the answer &lt;script&gt;", call(f"/t/{done}?raw=1", headers=me)[1])
        self.assertNotIn("localhost", call(f"/t/{done + 1}", headers=me)[1])  # outside results/
        self.assertEqual(call(f"/t/{done}")[0], 303)  # not signed in
        # changes: from the page with the cookie, and as JSON with the token
        code, _, h = call(f"/tasks/{waiting}", b"action=save&prompt=edited&tier=local&priority=2&at=",
                          {**form, **me, "Origin": base})
        self.assertEqual((code, h["Location"]), (303, f"/t/{waiting}?m=Saved%20%23{waiting}"))
        t = db.get(conn, waiting)
        self.assertEqual((t["prompt"], t["tier"], t["priority"], t["run_after"]), ("edited", "local", 2, None))
        self.assertEqual(call(f"/tasks/{waiting}", b"action=cancel",
                              {**form, **me, "Origin": "https://evil.example"})[0], 401)
        self.assertEqual(call(f"/tasks/{waiting}", b"action=cancel", form)[0], 401)
        auth = {"Content-Type": "application/json", "Authorization": "Bearer s3cret-token-123456"}
        code, text, _ = call(f"/tasks/{waiting}", json.dumps({"action": "now"}).encode(), auth)
        self.assertEqual(code, 200)
        self.assertIn("within a minute", json.loads(text)["message"])
        self.assertEqual(call(f"/tasks/{waiting}", b'{"action": "cancel"}', auth)[0], 200)
        self.assertEqual(call(f"/tasks/{waiting}", b'{"action": "cancel"}', auth)[0], 409)
        self.assertEqual(call("/tasks/999", b'{"action": "cancel"}', auth)[0], 404)
        self.assertEqual(db.get(conn, waiting)["status"], "cancelled")
        code, text, _ = call(f"/tasks/{done}", headers={"Authorization": "Bearer s3cret-token-123456"})
        self.assertEqual(json.loads(text)["result"], "# the answer <script>")
        code, _, h = call("/tasks", b"prompt=agent%3A+from+the+page&priority=5&at=&criteria=it+runs",
                          {**form, **me})
        self.assertEqual((code, h["Location"]), (303, "/?m=Queued%20%234"))
        self.assertEqual((db.get(conn, 4)["tier"], db.get(conn, 4)["criteria"]), ("agent", "it runs"))
        editor = call("/t/4", headers=me)[1]
        self.assertIn("name=criteria", editor)
        self.assertIn(">it runs</textarea>", editor)
        self.assertEqual(editor.count("it runs"), 1)
        # images the agent saved in its workspace show on the task's page, and nothing else does
        work = os.path.join(self.cfg["paths"]["work"], "4")
        for rel in ("shots/sign in.png", ".cache/hidden.png", "node_modules/x.png"):
            os.makedirs(os.path.dirname(os.path.join(work, rel)), exist_ok=True)
            open(os.path.join(work, rel), "wb").write(PNG)
        open(os.path.join(work, "page.svg"), "w").write("<svg onload=alert(1)>")
        os.symlink("/etc/hosts", os.path.join(work, "hosts.png"))
        page = call("/t/4", headers=me)[1]
        self.assertIn("src=/t/4/w/shots/sign%20in.png", page)
        self.assertNotIn("hidden.png", page)
        self.assertNotIn("node_modules", page)
        code, body, h = call("/t/4/w/shots/sign%20in.png", headers=me)
        self.assertEqual((code, h["Content-Type"]), (200, "image/png"))
        for bad in ("page.svg", "hosts.png", ".cache/hidden.png", "..%2F..%2Fq.db", "%2Fetc%2Fhosts"):
            self.assertEqual(call(f"/t/4/w/{bad}", headers=me)[0], 404, bad)
        self.assertEqual(call("/t/4/w/shots/sign%20in.png")[0], 303)  # not signed in
        srv.shutdown()

if __name__ == "__main__":
    unittest.main()


PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00"
       b"\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa75\x81"
       b"\x84\x00\x00\x00\x00IEND\xaeB`\x82")  # 1x1

class WorkflowTests(Base):
    def fits(self, cfg):
        figs = workflow.figures(cfg)
        for fig, _, _ in figs:
            self.assertEqual([line for line, w, room in fig.fits if w > room], [], fig.ident)
        return figs

    def test_figures_name_the_configured_backends_and_fit_their_boxes(self):
        cfg = workflow.example()
        page = workflow.render(cfg)
        for part in ("nano (mistral-5-nano)", "claude_api (claude-opus-5-5)", "claude_cli when the API",
                     "nano_agent (mistral-5-nano)", "claude_agent (Claude Code)", "01:00-07:00, 3 runs a night",
                     "codex reads the workspace", "codex leaves a handoff note;", "STATUS: DONE?",
                     "Priority 1-3, or", "after 3 failed attempts", "When something goes wrong",
                     "tonight&#x27;s API allowance", "billed per token"):
            self.assertIn(part, page, part)
        self.assertEqual(page.count("<svg"), 3)
        self.assertNotIn("<script", page)
        cfg["backends"]["cmd_review"] = {"type": "command", "argv": ["cmd", "-m", "qwen/qwen3.7-max"]}
        cfg["roles"]["stand_in"] = "cmd_review"
        page = "".join(fig.svg() for fig, _, _ in self.fits(cfg))
        for part in ("codex, then cmd_review, ", "cmd_review if it can&#x27;t"):
            self.assertIn(part, page, part)
        self.fits(cfg)
        # A file on its own carries its colours with it.
        static = workflow.figures(cfg)[2][0].svg(static=True)
        self.assertNotIn("var(--", static)
        self.assertNotIn("class=", static)
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', static)

    def test_figures_follow_a_bare_setup_and_changed_limits(self):
        self.cfg["limits"].update(escalate_after=1, max_attempts=4, hard_priority=2, max_timeouts=6)
        self.cfg["roles"]["classifier"] = "off"
        page = workflow.render(self.cfg)  # no agents, no vision model, no manager
        for part in ("No local agent is set up", "No Claude agent is set up", "No second reader",
                     "Claude reads them", "the classifier is off", "Priority 1-2, or",
                     "1 failed attempt?", "after 4 failed attempts", "(6 time-outs fail it)",
                     "the 4th time"):
            self.assertIn(part, page, part)
        self.fits(self.cfg)
        self.cfg["backends"]["a-backend-with-a-very-long-name-indeed"] = {
            "type": "openai_compat", "model": "some/extremely-long-model-name-that-goes-on-and-on"}
        self.cfg["roles"].update(local="a-backend-with-a-very-long-name-indeed",
                                 local_vision="a-backend-with-a-very-long-name-indeed")
        self.fits(self.cfg)

class DashboardTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        self.cfg["backends"]["claude_agent"] = {"type": "command", "argv": ["claude", "-p"],
                                                "window": [1, 5], "max_runs_per_night": 3}
        self.conn = db.connect(self.cfg["paths"]["db"])
        self.now = datetime.now().astimezone().replace(hour=14, minute=30, second=0, microsecond=0)
        self.done = db.add_task(self.conn, "summarise <b>logs</b>")
        db.update(self.conn, self.done, status="done", backend="local")
        self.busy = db.add_task(self.conn, "build the thing", tier="agent")
        db.update(self.conn, self.busy, status="running", backend="claude_agent")
        db.add_task(self.conn, "later")
        ts = db.iso(self.now.replace(hour=2))
        db.record_spend(self.conn, "local", self.done, "execute", 1000, 200, 0.0, ts=ts, secs=30)
        db.record_spend(self.conn, "claude_api", self.done, "review", 5000, 100, 0.25, ts=ts, secs=12)
        db.record_spend(self.conn, "claude_agent", self.busy, "execute", 90000, 3000, 0.0, ts=ts,
                        est_usd=1.5, secs=600)
        db.record_spend(self.conn, "gone", None, "execute", 5, 5, 0.0, secs=1,
                        ts=db.iso(self.now - timedelta(days=3)))
        open(os.path.join(self.tmp, "nightly.log"), "w").write(
            "#1 plan=None exec=local review=None\n\x1b[?25lLoading 5%\n  #1 -> <failed>: boom\n")

    def test_figures_and_page(self):
        d = dash.gather(self.cfg, self.conn, self.now, ping=False)
        today = d["by"]["today"]
        self.assertEqual((today["local"]["calls"], today["claude_api"]["usd"], today["claude_agent"]["est"]),
                         (1, 0.25, 1.5))
        self.assertNotIn("gone", today)
        self.assertIn("gone", d["by"]["week"])  # a backend no longer configured keeps its history
        self.assertEqual(d["daily"][self.now.date()]["claude_agent"]["secs"], 600)
        self.assertEqual((d["counts"]["queued"], d["finished"].get("done")), (1, 1))
        self.assertEqual([t["id"] for t in d["active"]], [self.busy])
        rows = {b["name"]: b for b in d["backends"]}
        self.assertEqual((rows["claude_agent"]["state"], rows["local"]["state"], rows["gone"]["state"]),
                         ("waiting", "ready", "removed"))  # 14:30 is outside the agent's hours
        self.assertIn("1 of 3 runs today", rows["claude_agent"]["limit"])
        self.assertEqual(d["logs"]["nightly"].splitlines(),
                         ["#1 plan=None exec=local review=None", "  #1 -> <failed>: boom"])
        self.assertFalse(d["running"])
        import fcntl
        with open(self.cfg["paths"]["db"] + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(dash.run_in_progress(self.cfg))
        page = dash.render(d)
        for part in (f"#{self.busy} running", "1 waiting", "$0.25", "summarise &lt;b&gt;logs&lt;/b&gt;",
                     "-&gt; &lt;failed&gt;: boom", f"<a href=/t/{self.done}>", "<svg", "claude_agent: 10m",
                     "✓ ready", "… waiting", "<th class=n>Billed<th class=n>Unbilled",
                     "<td class=n>-</td><td class=n>$1.50</td>", "<td class=n>$0.25</td><td class=n>-</td>"):
            self.assertIn(part, page, part)
        self.assertNotIn("<b>logs", page)
        view = dash.render(d, links=False, tasks=False)
        self.assertNotIn("href=/t/", view)
        self.assertNotIn("href=/>Queue", view)
        self.assertIn("href=/t/", dash.render(d, links=False))
        self.assertEqual(json.loads(dash.to_json(d))["budget"]["cycle_spent"], 0.25)
        self.assertEqual([dash._nice(v) for v in (0, 0.03, 0.4, 3, 37, 180, 5400)],
                         [1.0, 0.05, 0.5, 5, 50, 200, 10000])

    def test_breakdowns(self):
        db.record_spend(self.conn, "claude_api", self.busy, "plan", 9000, 900, 1.25, secs=40,
                        ts=db.iso(self.now.replace(hour=3)))
        d = dash.gather(self.cfg, self.conn, self.now, ping=False)
        # What added to each bucket, biggest first: billed API calls, and unbilled subscription work.
        self.assertEqual([(r["task_id"], r["role"], round(r["usd"], 2)) for r in d["items"]["api"]],
                         [(self.busy, "plan", 1.25), (self.done, "review", 0.25)])
        self.assertEqual([(r["backend"], round(r["usd"], 2)) for r in d["items"]["sub"]],
                         [("claude_agent", 1.5)])
        det = d["detail"]
        self.assertIn("costs nothing", det["local"]["about"])
        self.assertIn("only backend that spends money", det["claude_api"]["about"])
        self.assertIn("subscription", det["claude_agent"]["about"])
        self.assertIn("No longer in config", det["gone"]["about"])
        self.assertEqual(det["local"]["roles"], ["local"])  # the classifier is off in these tests
        self.cfg["roles"]["classifier"] = ""  # "" = the local model sizes tasks up
        again = dash.gather(self.cfg, self.conn, self.now, ping=False)
        self.assertEqual(again["detail"]["local"]["roles"], ["local", "classifier"])
        self.assertEqual([(r["role"], r["calls"]) for r in det["claude_api"]["by_role"]],
                         [("plan", 1), ("review", 1)])
        self.assertEqual(det["claude_agent"]["recent"][0]["task_id"], self.busy)
        page = dash.render(d)
        for part in ("data-open=dlg-api", "<dialog id=dlg-api", "API credit used this cycle: $1.50",
                     "claude_api plan", "<dialog id=dlg-sub", "Subscription work today: $1.50",
                     "data-open=dlg-b0", "<dialog id=dlg-b0", "does ordinary tasks",
                     "+$1.50 unbilled", "What it did, last 14 days"):
            self.assertIn(part, page, part)
        self.assertNotIn("7 days billed", page)  # the wide table's columns are gone
        json.loads(dash.to_json(d))

    def test_task_page_details_resubmit_and_guide(self):
        tid = db.add_task(self.conn, "port the app", tier="agent")
        db.update(self.conn, tid, status="failed", backend="local_agent", attempts=3,
                  last_error="not accepted: rejected by the reviewer (codex):",
                  feedback="FAIL\ninv.py ignores --low", session="local_agent abc")
        db.record_spend(self.conn, "local_agent", tid, "execute", 50000, 900, 0.0, secs=300)
        db.record_spend(self.conn, "codex", tid, "review", 70000, 500, 0.0, secs=25)
        open(os.path.join(self.tmp, "nightly.log"), "a").write(
            f"#{tid} plan=None exec=local_agent review=None\n"
            f"  #{tid} -> failed: local_agent: exit 1: first line\nrest of that error\n"
            f"#{tid}9 plan=None exec=local review=None\n")
        self.assertEqual(dash.task_log(self.cfg, tid), [
            f"nightly: #{tid} plan=None exec=local_agent review=None",
            f"nightly:   #{tid} -> failed: local_agent: exit 1: first line",
            "nightly: rest of that error"])
        t = db.get(self.conn, tid)
        detail = web.task_detail(self.cfg, self.conn, t)
        page = pages.task(t, None, detail=detail)
        for part in ("Model calls", "<b>codex</b> review", "inv.py ignores --low",
                     "rest of that error", "name=action value=resubmit", "name=action value=guide",
                     "Resubmit with these instructions", "href=/dashboard"):
            self.assertIn(part, page, part)
        # The view-only page shows the same record and has nothing to press.
        view = pages.task(t, None, detail=detail, readonly=True, elsewhere="https://studio.ts.net/")
        self.assertIn("inv.py ignores --low", view)
        self.assertIn("href='https://studio.ts.net/t/%d'" % tid, view)
        self.assertNotIn("<form", view)
        self.assertNotIn("<button", view)

        # Guide: a frontier model reads the record and proposes the instructions.
        self.cfg["roles"]["guide"] = "claude_cli"
        seen = Fake("DIAGNOSIS: It never handled --low.\nINSTRUCTIONS:\nAdd --low to inv.py, then test it.")
        with self.assertRaises(ValueError):  # nothing to read yet
            guide.start(self.cfg, self.conn, db.get(self.conn, db.add_task(self.conn, "new")), None,
                        {"claude_cli": seen}, thread=False)
        msg = guide.start(self.cfg, self.conn, t, "## Result\nhalf done", {"claude_cli": seen},
                          thread=False)
        self.assertIn("claude_cli is reading", msg)
        for part in ("port the app", "inv.py ignores --low", "half done", "rest of that error",
                     "codex review"):
            self.assertIn(part, seen.calls[0][0], part)
        g = guide.read(self.cfg, tid)
        self.assertEqual((g["state"], g["diagnosis"], g["instructions"]),
                         ("done", "It never handled --low.", "Add --low to inv.py, then test it."))
        self.assertEqual(self.conn.execute(
            "SELECT role FROM spend WHERE task_id=? ORDER BY rowid DESC", (tid,)).fetchone()[0], "guide")
        page = pages.task(t, None, detail=detail, guide=g)
        self.assertIn("It never handled --low.", page)
        self.assertIn(">Add --low to inv.py, then test it.</textarea>", page)
        guide.write(self.cfg, tid, state="pending", backend="claude_cli", started=time.time())
        self.assertIn("data-refresh=6", pages.task(t, None, detail=detail, guide=guide.read(self.cfg, tid)))
        self.assertIn("already being written", guide.start(self.cfg, self.conn, t, "x", {}, thread=False))
        # By default Claude on the subscription writes it, whatever its hours; the API only
        # while tonight's allowance lasts.
        self.cfg["roles"]["guide"] = ""
        self.assertEqual(guide.pick(self.cfg, self.conn, {"claude_cli": 1, "claude_api": 1}), "claude_cli")
        self.assertEqual(guide.pick(self.cfg, self.conn, {"claude_api": 1}), "claude_api")
        self.cfg["budget"]["conserve_night_cap_usd"] = self.cfg["budget"]["per_night_cap_usd"] = 0
        self.assertIsNone(guide.pick(self.cfg, self.conn, {"claude_api": 1}))

        # Resubmit: back in the queue, fresh attempts, the instructions on the end of the
        # prompt, the session kept, the guide used up.
        with self.assertRaises(ValueError):
            web.act(self.cfg, self.conn, tid, {"action": "resubmit", "extra": "  "})
        msg = web.act(self.cfg, self.conn, tid, {"action": "resubmit", "extra": "Add --low to inv.py."})
        t = db.get(self.conn, tid)
        self.assertIn("in the queue with your instructions", msg)
        self.assertEqual((t["status"], t["attempts"], t["session"]), ("queued", 0, "local_agent abc"))
        self.assertTrue(t["prompt"].startswith("port the app\n\nMore instructions, added "))
        self.assertTrue(t["prompt"].endswith(":\nAdd --low to inv.py."))
        self.assertIsNone(guide.read(self.cfg, tid))
        self.assertIn("Add these instructions", pages.task(t, None, detail=detail))
        with self.assertRaises(ValueError):  # not while a run is working on it
            web.act(self.cfg, self.conn, self.busy, {"action": "resubmit", "extra": "x"})

    def test_explains_the_next_agent_window_after_a_stalled_retry(self):
        self.cfg["roles"]["local_agent"] = "studio"
        self.cfg["backends"]["studio"] = {"type": "command"}
        now = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)
        task = dict(db.get(self.conn, self.busy), status="queued", run_after=db.iso(now))
        def notice():
            return web.agent_window_notice(self.cfg, task, now)
        self.assertEqual(notice(), "")
        task.update(attempts=1, timeouts=1)
        self.assertIn("claude_agent", notice())
        self.assertIn("01:00", notice())
        self.assertIn("Waiting for claude_agent", pages.task(task, None, detail={"window_notice": notice()}))
        self.cfg["roles"]["agent"] = ["claude_agent", "second"]
        self.cfg["backends"]["second"] = {"type": "command", "window": [20, 23]}
        self.assertIn("20:00", notice())
        self.cfg["backends"]["second"]["window"] = [16, 23]
        self.assertEqual(notice(), "")
        task.update(pending_review="check saved output")
        self.cfg["roles"]["agent"] = "claude_agent"
        self.assertEqual(notice(), "")

    def test_task_distinguishes_older_results_during_retries(self):
        tid = self.busy
        db.update(self.conn, tid, prompt="Check this example", criteria="All tests pass",
                  feedback="FAIL\n\n- Check the <script> tag",
                  last_error="not accepted: rejected by the reviewer (codex):")
        result = (f"# Task {tid}\n\nCheck this example\n\nDone when: All tests pass\n\n"
                  "## Result (inkling_trial, not accepted)\n\nFirst draft")
        t = db.get(self.conn, tid)
        page = pages.task(t, result, detail={})
        for part in ("data-refresh=30", "Previous attempt", "A retry is in progress",
                     "href=#feedback", "&lt;script&gt;", "First draft"):
            self.assertIn(part, page)
        self.assertEqual(page.count("Check this example"), 1)
        self.assertNotIn("Check the <script>", page)
        self.assertIn(html.escape(result), pages.task(t, result, raw=True))
        self.assertIn("Check this example", pages.task(t, result.replace("example", "earlier example")))
        db.update(self.conn, tid, status="done", last_error=None, feedback=None)
        done = pages.task(db.get(self.conn, tid), result, detail={})
        self.assertNotIn("data-refresh=30", done)
        self.assertNotIn("Previous attempt", done)

    def test_direct_dashboard_reads_require_the_configured_lan_and_host(self):
        from email.message import Message
        subnet = web._view_subnet("192.168.40.0/24")
        self.assertIsNotNone(subnet)
        for bad in ("", "0.0.0.0/0", "192.168.40.3/24", "100.64.0.0/10", "bad", True):
            with mock.patch("builtins.print"):
                self.assertIsNone(web._view_subnet(bad))
        def direct(peer="192.168.40.20", local="192.168.40.2", host="studio.local:8378", extra=None):
            headers = Message()
            headers["Host"] = host
            if extra:
                headers[extra] = "192.168.40.30"
            return web._direct_lan(subnet, peer, (local, 8378), headers, "Studio.local")
        self.assertTrue(direct())
        self.assertTrue(direct(host="192.168.40.2:8378"))
        for other in ("192.168.41.20", "127.0.0.1", "100.64.0.2", "10.0.0.1", "::1"):
            self.assertFalse(direct(peer=other))
            self.assertFalse(direct(local=other))
        for host in ("external.example:8378", "studio.local:8377", "192.168.40.3:8378"):
            self.assertFalse(direct(host=host))
        for header in ("Host", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto",
                       "X-Real-IP", "Forwarded"):
            self.assertFalse(direct(extra=header))

    def start_web(self, handler):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        def call(path, data=None, headers=None):
            req = urllib.request.Request(base + path, data=data, headers=headers or {})
            try:
                with opener.open(req) as r:
                    return r.status, r.read().decode(errors="replace"), r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode(), e.headers
        call.origin = base
        return call

    def test_lan_controls_allow_task_forms_uploads_and_job_actions(self):
        import ipaddress
        self.cfg["web"].update(view_lan_control=True, view_tasks=False)
        with mock.patch.object(web, "_view_subnet", return_value=ipaddress.ip_network("127.0.0.0/8")):
            lan = self.start_web(web.make_view_handler(self.cfg, "view-token-1234"))
        code, page, headers = lan("/")
        self.assertEqual(code, 200)
        self.assertIn("id=new-task", page)
        self.assertNotIn("Sign out", page)
        self.assertNotIn("Set-Cookie", headers)
        with mock.patch.object(dash, "services", return_value=[]):
            page = lan("/dashboard")[1]
            self.assertIn("href=/#new-task", page)
            self.assertIn("href=/>Queue", page)
            self.assertIn("Full control", page)
            self.assertEqual(lan("/dashboard.json")[0], 200)
        form = {"Origin": lan.origin, "Content-Type": "application/x-www-form-urlencoded"}
        body, ct = multipart({"prompt": "read the attached file"}, [("test.txt", b"test file")])
        code, _, h = lan("/tasks", body, {**form, "Content-Type": ct})
        self.assertEqual(code, 303)
        self.assertNotIn("Set-Cookie", h)
        rows = json.loads(lan("/tasks")[1])
        tid = next(t["id"] for t in rows if t["prompt"] == "read the attached file")
        self.assertEqual(lan(f"/t/{tid}/f/1")[1], "test file")
        self.assertIn("Run now", lan(f"/t/{tid}")[1])
        self.assertIn("Cancel task", lan(f"/t/{tid}")[1])
        path = f"/tasks/{tid}"
        self.assertEqual(lan(path, b"action=save&priority=2&prompt=updated", form)[0], 303)
        self.assertEqual(json.loads(lan(path)[1])["priority"], 2)
        self.assertEqual(lan(path, b"action=now", form)[0], 303)
        self.assertIsNotNone(db.get(self.conn, tid)["run_after"])
        for action, status in (("cancel", "cancelled"), ("retry", "queued")):
            self.assertEqual(lan(path, f"action={action}".encode(), form)[0], 303)
            self.assertEqual(db.get(self.conn, tid)["status"], status)
        as_json = {**form, "Content-Type": "application/json"}
        self.assertEqual(lan("/tasks", b'{"prompt":"second task"}', as_json)[0], 201)
        self.assertEqual(lan(f"/tasks/{self.busy}", b'{"action":"save","priority":4}', as_json)[0], 409)
        self.assertEqual(lan("/sms", b"Body=example", form)[0], 404)

    def test_lan_auto_override_on_submit_and_after_classification(self):
        import ipaddress
        self.cfg["web"].update(view_lan_control=True)
        with mock.patch.object(web, "_view_subnet", return_value=ipaddress.ip_network("127.0.0.0/8")):
            lan = self.start_web(web.make_view_handler(self.cfg, "view-token-1234"))
        headers = {"Origin": lan.origin, "Content-Type": "application/json"}
        self.assertIn("id=override-hours", lan("/")[1])
        code, body, _ = lan("/tasks", b'{"prompt":"example","override_hours":true}', headers)
        self.assertEqual(code, 201)
        tid = json.loads(body)["id"]
        self.assertIsNotNone(json.loads(body)["run_after"])
        self.assertTrue(db.get(self.conn, tid)["override_hours"])
        self.assertEqual(lan(f"/tasks/{tid}", b'{"action":"now"}', headers)[0], 200)
        self.assertTrue(db.classify(self.conn, db.get(self.conn, tid), "agent"))
        self.assertNotIn("Override hours and run", lan(f"/t/{tid}")[1])
        self.assertEqual(lan(f"/tasks/{tid}", b'{"action":"override_hours"}', headers)[0], 200)
        self.assertTrue(db.get(self.conn, tid)["override_hours"])
        self.assertEqual(lan("/tasks", b'{"prompt":"x","tier":"local","override_hours":true,"at":"2pm"}', headers)[0], 400)

    def test_lan_controls_recheck_network_and_origin_without_trusting_tokens(self):
        import ipaddress
        self.cfg["web"]["view_lan_control"] = True
        outside = self.start_web(web.make_view_handler(self.cfg, "view-token-1234"))
        self.assertIn("View token", outside("/")[1])  # no subnet set
        with mock.patch.object(web, "_view_subnet", return_value=ipaddress.ip_network("127.0.0.0/8")):
            lan = self.start_web(web.make_view_handler(self.cfg, "view-token-1234"))
            self.cfg["web"]["view_lan_control"] = "false"
            off = self.start_web(web.make_view_handler(self.cfg, "view-token-1234"))
        self.assertEqual(off("/tasks", b"prompt=x", {"Origin": off.origin})[0], 404)
        body, ct = multipart({"prompt": "blocked"}, [("file.txt", b"test")])
        with mock.patch.object(attachments, "Staged") as stage:
            for origin in (None, "null", "http://other.test", lan.origin + ".evil", "https" + lan.origin[4:]):
                h = {"Origin": origin} if origin else {}
                self.assertEqual(lan("/tasks", body, {**h, "Content-Type": ct})[0], 403)
                self.assertEqual(lan(f"/tasks/{self.done}", b"action=retry", h)[0], 403)
            stage.assert_not_called()
        cookie = lan("/login", b"token=view-token-1234")[2]["Set-Cookie"].split(";")[0]
        for client, override in ((outside, {}), (lan, {"X-Forwarded-Host": "example.com"}),
                                 (lan, {"Host": "example.com"})):
            h = {"Cookie": cookie, "Origin": client.origin, "Authorization": "Bearer view-token-1234",
                 **override}
            self.assertNotIn("<form", client(f"/t/{self.done}", headers=h)[1])
            self.assertEqual(client("/tasks", headers=h)[0], 404)
            self.assertEqual(client("/tasks", b"prompt=x", h)[0], 404)
            self.assertEqual(client(f"/tasks/{self.done}", b"action=retry", h)[0], 404)
        self.assertEqual(db.get(self.conn, self.done)["status"], "done")

    def test_served_to_the_signed_in_and_read_only_to_the_lan(self):
        start = self.start_web
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        with mock.patch.object(dash, "services", return_value=[("search", "SearXNG", False)]):
            main = start(web.make_handler(self.cfg, "s3cret-token-123456"))
            self.assertEqual(main("/dashboard")[0], 303)  # sign in first
            panel = "/dashboard?section=bhose"
            self.assertEqual(main(panel)[0], 303)
            self.assertEqual(main("/dashboard.json")[0], 401)
            cookie = main("/login", b"token=s3cret-token-123456", form)[2]["Set-Cookie"].split(";")[0]
            self.cfg["services"] = {"bhose": {"checks": ["http://127.0.0.1:8787/api/health"]}}
            self.assertIn("Waiting for samples", main(panel, headers={"Cookie": cookie})[1])
            code, page, _ = main("/dashboard", headers={"Cookie": cookie})
            self.assertEqual(code, 200)
            self.assertIn("✗ down", page)
            self.assertIn(f"<a href=/t/{self.done}>", page)
            self.assertIn("href=/dashboard", main("/", headers={"Cookie": cookie})[1])
            code, body, _ = main("/dashboard.json", headers={"Authorization": "Bearer s3cret-token-123456"})
            self.assertEqual((code, json.loads(body)["queue"]["queued"]), (200, 1))

            lan = start(web.make_view_handler(self.cfg, "view-token-1234"))
            self.assertIn("View token", lan(panel)[1])
            self.assertIn("View token", lan("/")[1])
            self.assertIn("View token", lan("/dashboard")[1])
            # Loopback simulates the trusted LAN for this disposable server only.
            import ipaddress
            with mock.patch.object(web, "_view_subnet", return_value=ipaddress.ip_network("127.0.0.0/8")):
                direct = start(web.make_view_handler(self.cfg, "view-token-1234"))
            for path in ("/", "/dashboard"):
                code, page, h = direct(path)
                self.assertEqual(code, 200)
                self.assertIn("Show only lines containing", page)
                self.assertNotIn("View token", page)
                self.assertNotIn("Sign out", page)
                self.assertNotIn("Set-Cookie", h)
            self.assertIn("How a task is worked", direct("/workflow")[1])
            self.assertIn("Log lines for this task", direct(f"/t/{self.done}")[1])
            self.assertNotIn("<form", direct(f"/t/{self.done}")[1])
            self.assertIn("View token", direct("/", headers={"Host": "other.example:8378"})[1])
            self.assertIn("View token", direct("/", headers={"Forwarded": "for=127.0.0.1"})[1])
            self.assertEqual(direct("/tasks", b"prompt=x", form)[0], 404)
            self.assertEqual(direct(f"/tasks/{self.done}", b"action=retry", form)[0], 404)
            self.assertEqual(direct("/dashboard.json")[0], 404)
            self.assertEqual(direct(f"/t/{self.done}/f/1")[0], 404)
            self.assertEqual(main("/dashboard")[0], 303)
            self.assertEqual(db.get(self.conn, self.done)["status"], "done")
            self.assertEqual(lan("/login", b"token=s3cret-token-123456", form)[0], 401)  # not the main one
            code, _, h = lan("/login", b"token=view-token-1234", form)
            self.assertEqual(code, 303)
            self.assertNotIn("Secure", h["Set-Cookie"])  # this listener is plain http
            seen = h["Set-Cookie"].split(";")[0]
            self.assertIn("Waiting for samples", lan(panel, headers={"Cookie": seen})[1])
            code, page, _ = lan("/dashboard", headers={"Cookie": seen})
            self.assertEqual(code, 200)
            self.assertIn("Sign out", page)
            self.assertIn("<h1>Dashboard</h1>", page)
            # A task's page is there to read, with nothing to press; not without signing in.
            self.assertIn(f"href=/t/{self.done}>", page)
            code, one, _ = lan(f"/t/{self.done}", headers={"Cookie": seen})
            self.assertEqual(code, 200)
            self.assertIn("Log lines for this task", one)
            self.assertNotIn("<form", one)
            self.assertIn("View token", lan(f"/t/{self.done}")[1])
            self.assertEqual(lan("/t/999", headers={"Cookie": seen})[0], 404)
            # Nothing else is there: no queue, no intake, no files, no changes, and no way in
            # with the main site's cookie.
            for path in ("/tasks", f"/tasks/{self.done}", f"/t/{self.done}/f/1", "/dashboard.json"):
                self.assertEqual(lan(path, headers={"Cookie": seen})[0], 404, path)
            self.assertEqual(lan("/tasks", b"prompt=x&token=view-token-1234", form)[0], 404)
            self.assertEqual(lan(f"/tasks/{self.done}", b"action=resubmit&extra=x",
                                 {**form, "Cookie": seen})[0], 404)
            self.assertEqual(db.get(self.conn, self.done)["status"], "done")
            # The main site's task page has the details and both new buttons, and they work.
            code, one, _ = main(f"/t/{self.done}", headers={"Cookie": cookie})
            self.assertIn("name=action value=resubmit", one)
            self.assertIn("Model calls", one)
            code, _, h = main(f"/tasks/{self.done}", b"action=resubmit&extra=shorter+please",
                              {**form, "Cookie": cookie})
            self.assertEqual((code, db.get(self.conn, self.done)["status"]), (303, "queued"))
            self.assertIn("shorter please", db.get(self.conn, self.done)["prompt"])
            # Explain workflow: linked from the dashboard and the queue, served to both.
            self.assertIn("href=/workflow>Workflow", page)
            self.assertIn("href=/workflow>Workflow", main("/", headers={"Cookie": cookie})[1])
            self.assertEqual(main("/workflow")[0], 303)
            self.assertIn("<svg", main("/workflow", headers={"Cookie": cookie})[1])
            self.assertIn("View token", lan("/workflow")[1])
            flow = lan("/workflow", headers={"Cookie": seen})[1]
            self.assertIn("How a task is worked", flow)
            self.assertIn("href=/dashboard>Dashboard", flow)
            self.assertNotIn("href=/>Queue", flow)
            self.cfg["web"]["view_tasks"] = False
            off = start(web.make_view_handler(self.cfg, "view-token-1234"))
            self.assertEqual(off(f"/t/{self.done}", headers={"Cookie": seen})[0], 404)
            self.assertNotIn("href=/t/", off("/dashboard", headers={"Cookie": seen})[1])
            self.assertIn("View token", lan("/dashboard", headers={"Cookie": cookie})[1])
            self.assertEqual(main("/dashboard", headers={"Cookie": seen})[0], 303)
            self.assertEqual(lan("/login", b"token=view-token-1234",
                                 {**form, "Origin": "http://evil.example"})[0], 401)
        with mock.patch.dict(os.environ, {"ELVES_VIEW_TOKEN": "v"}):
            self.assertNotIn("ELVES_VIEW_TOKEN", backends.environ({}, None))

def multipart(fields: dict, files: list[tuple[str, bytes]], field="files") -> tuple[bytes, str]:
    b = "XyZboundary"
    out = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                   for k, v in fields.items())
    for name, data in files:
        out += (f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + b"\r\n"
    return out + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"

class FileTests(Base):
    def stage(self, *items):
        st = attachments.Staged(self.cfg)
        for name, data in items:
            open(st.new_file(name), "wb").write(data)
        st.finish()
        return st

    def add(self, *items, **kw):
        with self.stage(*items) as st:
            return attachments.add_task(self.cfg, self.conn, kw.pop("prompt", "do it"), st, **kw)

    def test_kinds_and_names(self):
        st = self.stage(("shot.png", PNG), ("../../etc/notes.txt", b"hello\n"),
                        ("big.csv", b"a,b\n" * 60_000), ("doc.pdf", b"%PDF-1.7 ..."),
                        ("blob.bin", b"\x00\x01\x02"), ("empty.txt", b""), (None, b"x y"))
        self.assertEqual([(f["name"], f["kind"]) for f in st.files],
                         [("1-shot.png", "image"), ("2-notes.txt", "text"), ("3-big.csv", "data"),
                          ("4-doc.pdf", "pdf"), ("5-blob.bin", "data"), ("6-file", "text")])
        self.assertEqual(sorted(os.listdir(st.dir)), sorted(f["name"] for f in st.files))
        st.discard()
        self.assertEqual(attachments.sniff(b"\x00\x00\x00\x18ftypheic...."), "heic")

    def test_text_over_the_inline_budget_becomes_data(self):
        half = b"x" * (attachments.INLINE_MAX // 2 + 1)
        with self.stage(("a.txt", half), ("b.txt", half)) as st:
            self.assertEqual([f["kind"] for f in st.files], ["text", "data"])

    def test_tier_rules(self):
        tid = self.add(("shot.png", PNG))
        with self.assertRaisesRegex(ValueError, "local model"):
            db.change(self.conn, tid, tier="local")
        with self.assertRaisesRegex(ValueError, "local model"):
            self.add(("shot.png", PNG), tier="local")
        with self.assertRaisesRegex(ValueError, "agent tier"):
            self.add(("blob.bin", b"\x00\x01"))
        data = self.add(("blob.bin", b"\x00\x01"), tier="agent")
        with self.assertRaisesRegex(ValueError, "agent tier"):
            db.change(self.conn, data, tier="frontier")
        self.add(("notes.txt", b"plain"), tier="local")  # text is fine anywhere
        self.assertEqual(len(db.list_tasks(self.conn)), 3)
        self.assertEqual(sorted(os.listdir(self.cfg["paths"]["attachments"])),
                         sorted(str(t["id"]) for t in db.list_tasks(self.conn)))  # no strays

    def test_failed_move_adds_nothing(self):
        def boom(tid):
            raise OSError("disk full")
        with self.assertRaises(OSError):
            db.add_task(self.conn, "x", files=[{"name": "1-a", "kind": "text", "size": 1}],
                        on_insert=boom)
        self.assertEqual(db.list_tasks(self.conn), [])

    def test_old_image_column_is_migrated(self):
        path = os.path.join(self.tmp, "old.db")
        conn = db.connect(path)
        conn.execute("INSERT INTO tasks (created_at, updated_at, prompt, images) VALUES "
                     "('t', 't', 'x', '[\"1.png\"]')")
        conn.commit()
        conn.close()
        t = db.list_tasks(db.connect(path))[0]
        self.assertEqual(attachments.files(t), [{"name": "1.png", "kind": "image", "size": None}])

    def test_text_is_pasted_in_for_the_local_model(self):
        tid = self.add(("notes.txt", b"the secret word is plum"))
        self.night(5, hour=12).run()
        self.assertIn("the secret word is plum", self.fakes["local"].calls[0][0])
        self.assertIn("1-notes.txt", open(db.get(self.conn, tid)["result_path"]).read())

    def test_images_and_pdfs_go_to_the_api(self):
        self.add(("shot.png", PNG), ("doc.pdf", b"%PDF-1.7"), ("n.txt", b"see attached"))
        self.night(5, hour=12).run()  # conserve mode would normally stay local
        api = self.fakes["claude_api"]
        self.assertEqual(self.fakes["local"].calls, [])
        self.assertEqual([p.name for p in api.files], ["1-shot.png", "2-doc.pdf"])
        self.assertIn("see attached", api.calls[0][0])

    def test_cli_fallback_runs_in_the_files_folder(self):
        tid = self.add(("shot.png", PNG), tier="frontier")
        self.cfg["budget"]["conserve_night_cap_usd"] = 0  # no API allowance tonight
        self.night(5, hour=2).run()
        cli_ = self.fakes["claude_cli"]
        folder = os.path.join(self.cfg["paths"]["attachments"], str(tid))
        self.assertEqual((cli_.cwd, cli_.files), (folder, []))
        self.assertIn(os.path.join(folder, "1-shot.png"), cli_.calls[0][0])
        self.assertIn("Read tool", cli_.calls[0][0])

    def test_agent_gets_copies_in_its_workspace(self):
        self.cfg["backends"]["claude_agent"] = {"type": "command", "argv": ["x"], "window": [1, 5]}
        tid = self.add(("big.bin", b"\x00" * 1000), ("shot.png", PNG), tier="agent")
        def work(prompt, system):
            open(os.path.join(agent.cwd, "input", "1-big.bin"), "wb").write(b"changed")
            return "done\nSTATUS: DONE\nCHECK: grep -q changed input/1-big.bin"
        agent = Fake(work)
        self.night(18, hour=2, claude_agent=agent).run()
        self.assertIn("input/1-big.bin (data, 1000 bytes)", agent.calls[0][0])
        self.assertEqual(agent.files, [])
        original = attachments.paths(self.cfg, db.get(self.conn, tid))[0]
        self.assertEqual(original.read_bytes(), b"\x00" * 1000)  # the agent changed only its copy

    def test_missing_file_is_an_error_not_a_blind_answer(self):
        tid = self.add(("notes.txt", b"x"))
        os.remove(attachments.paths(self.cfg, db.get(self.conn, tid))[0])
        self.night(18, hour=12).run()
        self.assertIn("missing", db.get(self.conn, tid)["last_error"])

    def test_backends_attach_files(self):
        from pathlib import Path
        png, pdf = Path(self.tmp, "1.png"), Path(self.tmp, "2.pdf")
        png.write_bytes(PNG)
        pdf.write_bytes(b"%PDF-1.7")
        api = backends.AnthropicAPI("claude_api", {"model": "m"})
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}), \
             mock.patch.object(backends, "_post", return_value={"content": [{"type": "text", "text": "ok"}]}) as post:
            self.assertEqual(api.run("describe", files=[png, pdf]).text, "ok")
        content = post.call_args[0][2]["messages"][0]["content"]
        self.assertEqual([(c["type"], c.get("source", {}).get("media_type")) for c in content],
                         [("image", "image/png"), ("document", "application/pdf"), ("text", None)])
        with self.assertRaises(BackendError):
            backends.OpenAICompat("local", {"model": "m", "base_url": "x"}).run("x", files=[png])

    def test_multipart_streaming(self):
        import io
        big = os.urandom(3 * 1024 * 1024 + 7) + b"\r\n--XyZ"  # spans chunks, looks boundary-ish
        body, ctype = multipart({"prompt": "héllo", "tier": "agent"}, [("d.bin", big), ("", b"")])
        st = attachments.Staged(self.cfg)
        d = web.read_multipart(io.BytesIO(body), len(body), "XyZboundary", st.new_file)
        self.assertEqual((d["prompt"], d["tier"]), ("héllo", "agent"))
        st.finish()
        self.assertEqual(len(st.files), 1)
        self.assertEqual((st.dir / st.files[0]["name"]).read_bytes(), big)
        st.discard()
        with self.assertRaisesRegex(ValueError, "ended early"):
            web.read_multipart(io.BytesIO(body[:-100]), len(body), "XyZboundary",
                               attachments.Staged(self.cfg).new_file)

    def test_cli_add_file(self):
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        src = os.path.join(self.tmp, "report.csv")
        open(src, "w").write("a,b\n1,2\n")
        with mock.patch.object(config, "load", return_value=self.cfg), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["add", "-f", src, "sum column b"]), 0)
        self.assertIn("with 1 file", out.getvalue())
        t = db.list_tasks(db.connect(self.cfg["paths"]["db"]))[0]
        self.assertEqual(attachments.files(t)[0]["name"], "1-report.csv")
        with mock.patch.object(config, "load", return_value=self.cfg), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["add", "-f", os.path.join(self.tmp, "nope"), "x"]), 2)

    def test_results_of_earlier_tasks_can_be_attached(self):
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        conn = db.connect(self.cfg["paths"]["db"])
        nine = db.add_task(conn, "3B2 notes")
        res = os.path.join(self.tmp, f"{nine}.md")
        open(res, "w").write("# Task 1\n\nThe 3B2/400 ran System V.")
        db.update(conn, nine, status="done", result_path=res)
        pending = db.add_task(conn, "not done yet")
        outside = db.add_task(conn, "elsewhere")
        db.update(conn, outside, status="done", result_path="/etc/hosts")
        self.assertEqual(attachments.parse_refs(["9,#12", " 12 ", 3]), [9, 12, 3])
        with self.assertRaises(ValueError):
            attachments.parse_refs("nine")
        # CLI
        with mock.patch.object(config, "load", return_value=self.cfg), \
             contextlib.redirect_stdout(io.StringIO()) as out, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["add", "--from", str(nine), "build an emulator"]), 0)
            self.assertEqual(cli.main(["add", "--from", str(pending), "x"]), 2)
            self.assertEqual(cli.main(["add", "--from", str(outside), "x"]), 2)
            self.assertEqual(cli.main(["add", "--from", "99", "x"]), 2)
        self.assertIn("with 1 file", out.getvalue())
        self.assertIn(f"#{pending} has no result yet", err.getvalue())
        self.assertIn(f"#{outside} has no result yet", err.getvalue())  # not under results/
        self.assertIn("no task #99", err.getvalue())
        t = db.list_tasks(conn)[0]
        self.assertEqual(attachments.files(t)[0], {"name": "1-task-1.md", "kind": "text",
                                                   "size": os.path.getsize(res)})
        # The model gets it pasted in, like any text file.
        night = self.night(5, hour=12)
        night.conn = conn
        night.run()
        built = [c for c, _ in self.fakes["local"].calls if "build an emulator" in c][0]
        self.assertIn("Attached file 1-task-1.md:\n```\n# Task 1\n\nThe 3B2/400 ran System V.", built)
        # Web (JSON, a form with an upload, shorthand) and SMS
        self.cfg["web"]["sms_allow"] = ["+15550001111"]
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg, "s3cret-token-123456"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        def post(path, data, headers):
            req = urllib.request.Request(base + path, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        auth = {"Authorization": "Bearer s3cret-token-123456"}
        js = {**auth, "Content-Type": "application/json"}
        code, text = post("/tasks", json.dumps({"prompt": "use it", "from": "1"}).encode(), js)
        self.assertEqual((code, json.loads(text)["files"]), (201, 0))
        self.assertTrue(json.loads(text)["message"].endswith("with the result of #1"))
        code, text = post("/tasks", json.dumps({"prompt": "from #1: and this"}).encode(), js)
        self.assertEqual(code, 201)
        waiting = db.add_task(conn, "still waiting")  # the run above finished `pending`
        code, text = post("/tasks", json.dumps({"prompt": "x", "from": [waiting]}).encode(), js)
        self.assertEqual((code, json.loads(text)["message"]), (400, f"Not queued: #{waiting} has no result yet"))
        body, ctype = multipart({"prompt": "both", "from": "1"}, [("notes.txt", b"mine")])
        code, text = post("/tasks", body, {**auth, "Content-Type": ctype})
        self.assertEqual(json.loads(text)["message"].split(" with ")[1], "1 file and the result of #1")
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        code, text = post("/sms?key=s3cret-token-123456",
                          b"From=%2B15550001111&Body=from+%231%3A+summarise", form)
        self.assertIn("with the result of #1", text)
        code, text = post("/sms?key=s3cret-token-123456",
                          b"From=%2B15550001111&Body=from+%2399%3A+x", form)
        self.assertIn("Not queued: no task #99", text)
        srv.shutdown()
        rows = db.list_tasks(conn, limit=6)
        self.assertEqual([r["prompt"] for r in rows], ["summarise", "both", "still waiting",
                                                       "and this", "use it", "build an emulator"])
        self.assertEqual([f["name"] for f in attachments.files(rows[1])], ["1-notes.txt", "2-task-1.md"])
        self.assertEqual(rows[0]["source"], "sms")

    def test_web_upload_and_view(self):
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg, "s3cret-token-123456"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        def call(path, data=None, headers=None):
            req = urllib.request.Request(base + path, data=data, headers=headers or {})
            try:
                with opener.open(req) as r:
                    return r.status, r.read(), r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.read(), e.headers
        files = [("shot.png", PNG), ("page.html", b"<script>alert(1)</script>"),
                 ("data.bin", b"\x00\x01")]
        body, ctype = multipart({"prompt": "make an app like this", "tier": "agent"}, files)
        self.assertEqual(call("/tasks", body, {"Content-Type": ctype})[0], 401)
        bearer = {"Authorization": "Bearer s3cret-token-123456"}
        code, out, _ = call("/tasks", body, {"Content-Type": ctype, **bearer})  # a Shortcut
        self.assertEqual((code, json.loads(out)["files"]), (201, 3))
        old, ctype2 = multipart({"prompt": "0.4 shortcut"}, [("s.png", PNG)], field="images")
        self.assertEqual(call("/tasks", old, {"Content-Type": ctype2, **bearer})[0], 201)
        auto, ctype3 = multipart({"prompt": "x"}, [("data.bin", b"\x00")])
        code, out, _ = call("/tasks", auto, {"Content-Type": ctype3, **bearer})
        self.assertEqual(code, 400)
        self.assertIn("agent tier", json.loads(out)["error"])
        cookie = call("/login", b"token=s3cret-token-123456",
                      {"Content-Type": "application/x-www-form-urlencoded"})[2]["Set-Cookie"].split(";")[0]
        me = {"Cookie": cookie}
        code, _, h = call("/tasks", auto, {"Content-Type": ctype3, **me, "Origin": base})  # the form
        self.assertEqual((code, h["Location"][:15]), (303, "/?m=Not%20queue"))
        empty, ctype4 = multipart({"prompt": "no file"}, [("", b"")])  # form sent with none chosen
        self.assertEqual(call("/tasks", empty, {"Content-Type": ctype4, **me})[0], 303)
        page = call("/t/1", headers=me)[1].decode()
        self.assertIn("<img src=/t/1/f/1", page)
        self.assertIn("2-page.html", page)
        self.assertIn("3 files", call("/", headers=me)[1].decode())
        code, img, h = call("/t/1/f/1", headers=me)
        self.assertEqual((code, img, h["Content-Type"]), (200, PNG, "image/png"))
        code, _, h = call("/t/1/f/2", headers=me)  # HTML is shown as text, never run
        self.assertEqual(h["Content-Type"], "text/plain; charset=utf-8")
        code, _, h = call("/t/1/f/3", headers=me)
        self.assertEqual((h["Content-Type"], h["Content-Disposition"]),
                         ("application/octet-stream", 'attachment; filename="3-data.bin"'))
        self.assertEqual(call("/t/1/f/1")[0], 303)  # not signed in
        self.assertEqual(call("/t/1/f/4", headers=me)[0], 404)
        self.assertEqual(call("/tasks/1/f/1", headers=bearer)[0], 200)
        self.assertEqual([f["kind"] for f in json.loads(call("/tasks/1", headers=bearer)[1])["files"]],
                         ["image", "text", "data"])
        srv.shutdown()
        rows = db.list_tasks(db.connect(self.cfg["paths"]["db"]))
        self.assertEqual([(r["prompt"], len(attachments.files(r))) for r in rows],
                         [("no file", 0), ("0.4 shortcut", 1), ("make an app like this", 3)])

def make_pdf(pages: int) -> bytes:
    """A minimal valid PDF with a line of text on each page."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join(f"{3 + 2 * i} 0 R" for i in range(pages)), pages)]
    for i in range(pages):
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
                    f"/Resources << /Font << /F1 {3 + 2 * pages} 0 R >> >> >>")
        stream = f"BT /F1 24 Tf 72 700 Td (Page {i + 1}) Tj ET"
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for n, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{n} 0 obj\n{o}\nendobj\n".encode()
    x = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()
    return bytes(out)

class LocalVisionTests(Base):
    stage = FileTests.stage
    def setUp(self):
        super().setUp()
        self.cfg["backends"]["local_vision"] = {"type": "openai_compat", "vision": True}
        self.cfg["roles"]["local_vision"] = "local_vision"

    def night(self, day, hour=2, **fakes):
        return super().night(day, hour, local_vision=Fake("i see it"), **fakes)

    def test_images_go_to_the_local_vision_model(self):
        tid = self.add(("shot.png", PNG), tier="local")  # allowed now
        self.night(18, hour=12).run()
        v = self.fakes["local_vision"]
        self.assertEqual([p.name for p in v.files], ["1-shot.png"])
        self.assertEqual(self.fakes["claude_api"].calls, [])  # no planner or reviewer
        self.assertEqual(db.get(self.conn, tid)["backend"], "local_vision")

    def test_auto_prefers_local_vision_then_escalates(self):
        tid = self.add(("shot.png", PNG))
        db.update(self.conn, tid, attempts=2)
        self.night(18, hour=12).run()
        self.assertEqual(db.get(self.conn, tid)["backend"], "claude_api")
        self.assertEqual(self.fakes["local_vision"].calls, [])

    def test_frontier_and_endgame_still_use_claude(self):
        a = self.add(("shot.png", PNG), tier="frontier")
        b = self.add(("shot.png", PNG), priority=1)
        self.night(28, hour=12).run()  # endgame: hard tasks go to Claude
        self.assertEqual([db.get(self.conn, t)["backend"] for t in (a, b)], ["claude_api"] * 2)

    def test_without_vision_backend_local_is_refused(self):
        self.cfg["roles"]["local_vision"] = ""
        with self.assertRaisesRegex(ValueError, "can't see images"):
            self.add(("shot.png", PNG), tier="local", vision=False)

    def add(self, *items, **kw):
        kw.setdefault("vision", attachments.local_vision(self.cfg))
        with self.stage(*items) as st:
            return db.add_task(self.conn, kw.pop("prompt", "do it"), files=st.files,
                               on_insert=st.commit, **kw)

    def test_long_pdf_is_refused_for_local_and_goes_to_claude_on_auto(self):
        files = [{"name": "1-a.pdf", "kind": "pdf", "size": 9, "pages": 40}]
        with self.assertRaisesRegex(ValueError, "up to 20 pages"):
            attachments.check_tier("local", files, vision=True)
        attachments.check_tier("auto", files, vision=True)
        self.assertFalse(attachments.local_can_see(files))
        self.assertFalse(attachments.local_can_see([{"name": "x", "kind": "pdf", "pages": None}]))

    @unittest.skipUnless(shutil.which("swiftc"), "needs macOS with swiftc")
    def test_pdf_pages_are_counted_and_rendered(self):
        tid = self.add(("doc.pdf", make_pdf(3)), tier="local")
        t = db.get(self.conn, tid)
        f = attachments.files(t)[0]
        self.assertEqual((f["kind"], f["pages"]), ("pdf", 3))
        self.night(18, hour=12).run()
        v = self.fakes["local_vision"]
        self.assertEqual([p.name for p in v.files], ["page-001.png", "page-002.png", "page-003.png"])
        self.assertTrue(all(attachments.sniff(p.read_bytes()[:16]) == "png" for p in v.files))
        self.assertIn("1-doc.pdf (3 pages, images 1-3)", v.calls[0][0])

    def test_openai_backend_sends_data_urls(self):
        from pathlib import Path
        png = Path(self.tmp, "1.png")
        png.write_bytes(PNG)
        b = backends.OpenAICompat("v", {"model": "m", "base_url": "http://x/v1", "vision": True})
        reply = {"choices": [{"message": {"content": "a dot"}}]}
        with mock.patch.object(backends, "_post", return_value=reply) as post:
            self.assertEqual(b.run("what", files=[png]).text, "a dot")
        content = post.call_args[0][2]["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "what"})
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,iVBOR"))

class MarkdownTests(unittest.TestCase):
    def test_blocks(self):
        from elves import md
        out = md.render("# Title\n\nSome **bold** and `x<y`.\n\n1. one\n2. two\n   - sub\n\n"
                        "- [x] done\n\n| a | b |\n|---|--:|\n| 1 | 2 |\n\n```sh\necho <hi>\n```\n> q")
        for want in ("<h1>Title</h1>", "<strong>bold</strong>", "<code>x&lt;y</code>",
                     "<ol><li>one</li><li>two\n<ul><li>sub</li></ul></li></ol>", "<li>☑ done</li>",
                     "<th>a</th>", "<td style=text-align:right>2</td>",
                     '<pre><code class="lang-sh">echo &lt;hi&gt;</code></pre>', "<blockquote><p>q</p>"):
            self.assertIn(want, out)

    def test_nothing_from_the_source_becomes_markup(self):
        from elves import md
        out = md.render('<script>alert(1)</script> <img src=x onerror=alert(1)>\n\n'
                        '[a](javascript:alert(1)) [b](//evil.example) [c](https://ok.example/p_(1))'
                        ' [d](x" onmouseover="y) https://ok.example/?a=1&b="2"\n\n'
                        '`<b>` **<i>x</i>** | not | a | table |')
        self.assertNotIn("<script", out)
        self.assertNotIn("<img", out)
        self.assertNotIn("<i>", out)
        self.assertNotIn("javascript:", out.split("href")[0] + "".join(
            h.split(">")[0] for h in out.split("href=")[1:]))
        self.assertNotIn("evil.example\"", out)
        hrefs = [h.split('"')[1] for h in out.split("href=")[1:]]
        self.assertEqual(hrefs, ["https://ok.example/p_(1)", "https://ok.example/?a=1&amp;b=&quot;2"])
        self.assertNotIn("&amp;quot;", out)
        self.assertNotIn("onmouseover=\"", out)

class SizeUpAndUsageTests(Base):
    def test_auto_tasks_are_sized_up_once(self):
        self.cfg["roles"]["classifier"] = ""  # the local model
        self.cfg["backends"]["claude_agent"] = {"type": "command", "argv": ["x"], "window": [1, 5]}
        build = db.add_task(self.conn, "clone github.com/x/y and add a dark mode")
        news = db.add_task(self.conn, "find reviews of the new show")
        poem = db.add_task(self.conn, "write a haiku")
        verdicts = {"clone": "AGENT", "reviews": "**WEB**", "haiku": "ANSWER, clearly"}
        def local(prompt, system):
            if system and system.startswith("Sort a task"):
                return next(v for k, v in verdicts.items() if k in prompt)
            return "local answer"
        agent = Fake("built it\nSTATUS: DONE\nCHECK: test -d .")
        self.night(18, hour=2, local=Fake(local), claude_agent=agent).run()
        b, n, p = (db.get(self.conn, i) for i in (build, news, poem))
        self.assertEqual((b["tier"], b["needs"], b["backend"]), ("agent", "agent", "claude_agent"))
        self.assertEqual((n["tier"], n["needs"], n["backend"]), ("auto", "web", "claude_api"))
        self.assertEqual((p["needs"], p["backend"]), ("answer", "local"))
        sorts = [c for c in self.fakes["local"].calls if c[1].startswith("Sort a task")]
        self.assertEqual(len(sorts), 3)
        db.change(self.conn, poem, ("done",), prompt="write two haiku")  # an edit sizes it up again
        self.assertIsNone(db.get(self.conn, poem)["needs"])

    def test_web_tasks_wait_for_claude_rather_than_go_local(self):
        tid = db.add_task(self.conn, "latest news")
        db.update(self.conn, tid, needs="web")
        self.cfg["budget"]["conserve_night_cap_usd"] = 0.0  # no API allowance tonight
        self.cfg["budget"]["per_night_cap_usd"] = 0.0
        self.cfg["backends"]["claude_cli"]["window"] = [1, 2]
        stats = self.night(18, hour=3).run()
        self.assertEqual((stats["skipped"], db.get(self.conn, tid)["status"]), (1, "queued"))

    def test_time_tokens_and_cost_are_recorded_and_shown(self):
        tid = db.add_task(self.conn, "x", tier="frontier")
        self.night(18, hour=2).run()
        t = db.get(self.conn, tid)
        self.assertIsNotNone(t["secs"])
        u = db.usage(self.conn, [tid])[tid]
        self.assertEqual((u["in"], u["out"], u["usd"], u["est"]), (10, 20, 0.5, 0.5))
        html_ = pages.task(t, "done", usage=u)
        self.assertIn("<b>Tokens</b> 30 (10 in, 20 out)", html_)
        self.assertIn("$0.50 API credit", html_)
        self.assertIn("30 tok · $0.50", pages.row(t, u))
        db.record_spend(self.conn, "claude_agent", tid, "execute", 1000, 50, 0.0, est_usd=1.25)
        u = db.usage(self.conn, [tid])[tid]
        self.assertIn("$1.25 unbilled", pages.cost(u))
        self.assertEqual(pages.cost({"usd": 0.0, "est": 0.0}), "$0 (local)")
        self.assertEqual((pages.duration(59), pages.duration(754), pages.duration(4000)),
                         ("59s", "12m 34s", "1h 06m"))

    def test_claude_and_opencode_json_output(self):
        r = backends.parse_output("claude-json", 'noise\n' + json.dumps(
            {"result": "pong\nSTATUS: DONE", "total_cost_usd": 0.11, "usage": {
                "input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50,
                "output_tokens": 4}}))
        self.assertEqual((r.text, r.tokens_in, r.tokens_out, r.usd, r.est_usd),
                         ("pong\nSTATUS: DONE", 152, 4, 0.0, 0.11))
        lines = [{"type": "text", "part": {"text": "\n\nhello"}},
                 {"type": "step_finish", "part": {"cost": 0, "tokens": {"input": 70, "output": 4,
                                                  "reasoning": 6, "cache": {"read": 10, "write": 0}}}},
                 {"type": "text", "part": {"text": "STATUS: DONE"}},
                 {"type": "step_finish", "part": {"tokens": {"input": 90, "output": 1}}}]
        r = backends.parse_output("opencode-json", "\n".join(json.dumps(x) for x in lines))
        self.assertEqual((r.text, r.tokens_in, r.tokens_out), ("hello\n\nSTATUS: DONE", 170, 11))
        self.assertEqual(backends.parse_output("text", " plain \n").text, "plain")

    def test_api_continues_paused_turns_and_explains_an_empty_reply(self):
        api = backends.AnthropicAPI("claude_api", {"model": "m", "price_in": 4.0, "price_out": 20.0,
                                                  "server_tools": ["web_search", "web_fetch"],
                                                  "effort": "high"})
        paused = {"stop_reason": "pause_turn", "content": [{"type": "server_tool_use", "id": "s"}],
                  "usage": {"input_tokens": 100, "output_tokens": 10,
                            "server_tool_use": {"web_search_requests": 2}}}
        final = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "answer"}],
                 "usage": {"input_tokens": 200, "output_tokens": 20}}
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}), \
             mock.patch.object(backends, "_post", side_effect=[paused, final]) as post:
            res = api.run("q")
        self.assertEqual((res.text, res.tokens_in, res.tokens_out), ("answer", 300, 30))
        self.assertAlmostEqual(res.usd, (300 * 4 + 30 * 20) / 1e6 + 0.02)
        body = post.call_args_list[1].args[2]
        self.assertEqual([t["name"] for t in body["tools"]], ["web_search", "web_fetch"])
        self.assertEqual(body["output_config"], {"effort": "high"})
        self.assertEqual(body["max_tokens"], 32000)
        self.assertEqual(body["messages"][1]["role"], "assistant")  # the paused turn went back
        thought = {"stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": ""}],
                   "usage": {"input_tokens": 50, "output_tokens": 32000}}
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}), \
             mock.patch.object(backends, "_post", return_value=thought):
            with self.assertRaises(backends.SpentError) as cm:
                api.run("q")
        self.assertIn("used all 32000 output tokens", str(cm.exception))
        self.assertEqual(cm.exception.result.tokens_out, 32000)

    def test_a_failed_billed_call_is_still_recorded(self):
        tid = db.add_task(self.conn, "x", tier="frontier")
        class Spent:
            def run(self, *a, **k):
                raise backends.SpentError("claude_api: used all", Result("", 5, 9, 0.25))
        self.night(18, hour=2, claude_api=Spent()).run()
        u = db.usage(self.conn, [tid])[tid]
        self.assertEqual((u["in"], u["out"], u["usd"]), (5, 9, 0.25))

class SearchAndArchiveTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        self.conn = conn = db.connect(self.cfg["paths"]["db"])
        self.notes = db.add_task(conn, "Research the 3B2")
        res = os.path.join(self.tmp, f"{self.notes}.md")
        open(res, "w").write("# Notes\n\nThe 3B2/400 ran System V on a WE 32100 <b>CPU</b>.")
        db.update(conn, self.notes, status="done", result_path=res)
        self.other = db.add_task(conn, "Summarise the weather")
        db.update(conn, self.other, status="done", result_path="/etc/hosts")  # outside results
        self.waiting = db.add_task(conn, "still waiting, system unknown")

    def test_search_matches_prompts_and_results(self):
        conn, found = self.conn, lambda q: [(t["id"], s) for t, s in db.search(self.conn, q, self.tmp)]
        self.assertEqual(found("  "), [])
        self.assertEqual(found("nothing-like-this"), [])
        (tid, snippet), = found("we SYSTEM v")  # every word, any case, from the result
        self.assertEqual(tid, self.notes)
        self.assertIn("ran System V on a WE 32100", snippet)
        self.assertEqual(found("weather"), [(self.other, "")])  # the prompt alone
        self.assertEqual([i for i, _ in found("system")], [self.waiting, self.notes])
        self.assertEqual(found("localhost"), [])  # a result path outside the folder isn't read
        db.archive(conn, self.notes)
        self.assertEqual([i for i, _ in found("32100")], [self.notes])  # archived still found

    def test_archive_rules(self):
        conn = self.conn
        with self.assertRaises(ValueError):
            db.archive(conn, self.waiting)
        with self.assertRaises(LookupError):
            db.archive(conn, 99)
        before = db.get(conn, self.notes)["updated_at"]
        db.archive(conn, self.notes)
        t = db.get(conn, self.notes)
        self.assertEqual((t["archived"], t["updated_at"], t["status"]), (1, before, "done"))
        self.assertTrue(os.path.isfile(t["result_path"]))
        self.assertEqual([r["id"] for r in db.list_tasks(conn, archived=True)], [self.notes])
        self.assertNotIn(self.notes, [r["id"] for r in db.list_tasks(conn, archived=False)])
        db.archive(conn, self.notes, False)
        self.assertEqual(db.get(conn, self.notes)["archived"], 0)
        db.archive(conn, self.notes)
        db.requeue(conn, self.notes)  # running it again brings it back
        self.assertEqual(db.get(conn, self.notes)["archived"], 0)

    def test_old_database_gains_the_column(self):
        path = os.path.join(self.tmp, "old.db")
        import sqlite3
        old = sqlite3.connect(path)
        lines = [l for l in db.SCHEMA.splitlines() if "archived" not in l]
        self.assertEqual(len(lines), len(db.SCHEMA.splitlines()) - 1)
        old.executescript("\n".join(lines)
                          .replace("secs REAL,   ", "secs REAL    ", 1))
        old.execute("INSERT INTO tasks (created_at, updated_at, prompt) VALUES ('a', 'a', 'x')")
        old.commit()
        old.close()
        self.assertEqual(db.get(db.connect(path), 1)["archived"], 0)

    def test_cli(self):
        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(config, "load", return_value=self.cfg), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                return cli.main(list(argv)), out.getvalue(), err.getvalue()
        code, out, _ = run("search", "system", "v")
        self.assertEqual(code, 0)
        self.assertIn(f"#{self.notes} ", out)
        self.assertIn("ran System V", out)
        self.assertEqual(run("search", "zzz")[0], 1)
        self.assertEqual(run("archive", str(self.notes))[:2], (0, f"archived #{self.notes}\n"))
        self.assertIn("(archived) Research", run("list")[1])
        self.assertIn("(archived)", run("search", "32100")[1])
        code, out, _ = run("add", "--from", str(self.notes), "build on it")  # still referable
        self.assertEqual((code, out.strip().endswith("with 1 file(s)")), (0, True))
        self.assertEqual(run("archive", str(self.waiting))[0], 1)
        self.assertEqual(run("unarchive", str(self.notes))[0], 0)
        self.assertEqual(db.get(self.conn, self.notes)["archived"], 0)

    def test_web(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg, "s3cret-token-123456"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        def call(path, data=None, headers=None):
            req = urllib.request.Request(base + path, data=data, headers=headers or {})
            try:
                with opener.open(req) as r:
                    return r.status, r.read().decode(), r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode(), e.headers
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        me = {"Cookie": call("/login", b"token=s3cret-token-123456", form)[2]["Set-Cookie"].split(";")[0]}
        n = self.notes
        home = call("/", headers=me)[1]
        self.assertIn(f"aria-label='Archive #{n}'", home)
        self.assertNotIn(f"aria-label='Archive #{self.waiting}'", home)  # not finished
        code, _, h = call(f"/tasks/{n}", b"action=archive&back=home", {**form, **me, "Origin": base})
        self.assertEqual((code, h["Location"][:13]), (303, "/?m=Archived%"))
        home = call("/", headers=me)[1]
        self.assertNotIn("Research the 3B2", home)
        self.assertIn("Summarise the weather", home)
        old = call("/?archived=1", headers=me)[1]
        self.assertIn("Research the 3B2", old)
        self.assertIn(f"aria-label='Unarchive #{n}'", old)
        hit = call("/?q=system+v", headers=me)[1]  # archived, and still found
        self.assertIn("Matches for “system v”", hit)
        self.assertIn("ran System V on a WE 32100 &lt;b&gt;CPU&lt;/b&gt;", hit)
        self.assertIn("<span class='pill cancelled'>archived</span>", hit)
        self.assertIn("<input name=from id=from ", hit)
        self.assertIn(f"aria-label='Use the result of #{n}'", hit)
        self.assertIn(f"v.push(&#x27;{n}&#x27;)", hit)
        both = call("/?q=system", headers=me)[1]  # a task with no result can't be used
        self.assertNotIn(f"Use the result of #{self.waiting}", both)
        self.assertIn('value="&lt;i&gt;"', call("/?q=%3Ci%3E", headers=me)[1])
        self.assertIn("No task", call("/?q=zzz", headers=me)[1])
        page = call(f"/t/{n}", headers=me)[1]
        self.assertIn("value=unarchive", page)
        self.assertIn("The 3B2/400 ran", page)  # the result is still there
        code, _, h = call(f"/tasks/{n}", b"action=unarchive&back=archived", {**form, **me, "Origin": base})
        self.assertEqual((code, h["Location"][:15]), (303, "/?archived=1&m="))
        self.assertIn("Research the 3B2", call("/", headers=me)[1])
        # JSON
        js = {"Authorization": "Bearer s3cret-token-123456", "Content-Type": "application/json"}
        code, out, _ = call(f"/tasks/{n}", b'{"action": "archive"}', js)
        self.assertEqual((code, json.loads(out)["task"]["archived"]), (200, 1))
        code, out, _ = call(f"/tasks/{self.waiting}", b'{"action": "archive"}', js)
        self.assertEqual(code, 400)
        self.assertEqual(call("/tasks?q=32100")[0], 401)
        code, out, _ = call("/tasks?q=32100", headers=js)
        got = json.loads(out)
        self.assertEqual([(t["id"], t["archived"]) for t in got], [(n, 1)])
        self.assertIn("WE 32100", got[0]["snippet"])
        code, out, _ = call("/tasks", json.dumps({"prompt": "use it", "from": n}).encode(), js)
        self.assertEqual(code, 201)  # an archived result can still be attached

class Web(webtools.Session):
    """A Session over canned search results and pages: no network."""
    def __init__(self, results, pages, files=(), dead=()):
        super().__init__("http://searx")
        self.results, self.canned, self.canned_files, self.canned_dead = results, pages, set(files), set(dead)
    def search(self, query):
        self.searches.append(query)
        hits = [{"title": t, "url": u, "snippet": ""} for t, u in self.results.get(query, [])]
        self.seen.update(webtools.norm(h["url"]) for h in hits)
        return hits
    def open(self, url, browse=True):
        if url in self.pages:
            return self.pages[url]
        if url in self.canned_files:
            self.files[url] = "a application/gzip file"
        elif url in self.canned and url not in self.canned_dead:
            self.pages[url] = self.canned[url]
            self.seen.update(webtools.norm(u) for u in webtools.urls_in(self.canned[url]))
            return self.canned[url]
        else:
            self.errors.setdefault(url, "HTTP 404")
        return None

class Model:
    """A scripted model: replies by which stage's system prompt it is given."""
    def __init__(self, **replies):
        self.replies, self.calls = replies, []
    def __call__(self, prompt, system):
        stage = next(k for k, v in (("plan", "planning web research"), ("pick", "choosing which search"),
                                    ("read", "reading one web page"), ("write", "using only the research notes"),
                                    ("fix", "correcting a research result"), ("check", "checking a research result"))
                     if v in system)
        self.calls.append((stage, prompt))
        r = self.replies[stage]
        if callable(r):
            return r(prompt)
        return r.pop(0) if isinstance(r, list) else r

class LocalSearchTests(Base):
    def serve(self, routes):
        from http.server import BaseHTTPRequestHandler
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                # Record the request before the client can receive the response and check the log.
                H.seen.append(self.path)
                code, ctype, body, *extra = routes.get(self.path.split("?")[0], (404, "text/plain", b"no"))
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *a):
                pass
        H.seen = []
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}", H.seen

    def test_only_public_http_urls_are_fetched(self):
        for bad in ("file:///etc/passwd", "ftp://example.com/x", "http://127.0.0.1:8377/",
                    "http://localhost:1234/v1/models", "http://192.168.4.1/", "http://[::1]/",
                    "http://169.254.169.254/latest", "http://10.0.0.5/", "notaurl"):
            with self.assertRaises(webtools.Refused, msg=bad):
                webtools.check_url(bad)
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(webtools.socket, "getaddrinfo", return_value=public):
            self.assertEqual(webtools.check_url("https://example.com/a?b=1"), "https://example.com/a?b=1")
        mixed = public + [(2, 1, 6, "", ("10.0.0.5", 443))]  # one private address is enough
        with mock.patch.object(webtools.socket, "getaddrinfo", return_value=mixed):
            with self.assertRaises(webtools.Refused):
                webtools.check_url("https://rebind.example/")
        s = webtools.Session("http://127.0.0.1:1")
        self.assertIsNone(s.open("http://127.0.0.1:8377/"))
        self.assertIn("not on the public internet", s.errors["http://127.0.0.1:8377/"])
        with mock.patch.object(webtools, "check_url", side_effect=webtools.Refused("no")) as chk:
            with self.assertRaises(webtools.Refused):  # each redirect is checked too
                webtools._Redirects().redirect_request(None, None, 302, "", {}, "http://10.0.0.5/")
        chk.assert_called_once_with("http://10.0.0.5/")

    def jev(self, pages, token="tok"):
        """A stand-in for the Jev browser service: pages maps a URL to the job it ends as."""
        from http.server import BaseHTTPRequestHandler
        log, jobs = [], {}
        class H(BaseHTTPRequestHandler):
            def reply(self, code, body=None):
                raw = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            def handle_it(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                log.append((self.command, self.path, body))
                if self.headers.get("Authorization") != f"Bearer {token}":
                    return self.reply(401, {"detail": "no"})
                if self.command == "POST" and self.path == "/v1/jobs":
                    jobs["j1"] = pages[body["url"]]
                    return self.reply(202, {"id": "j1", "status": "queued"})
                if self.command == "GET":
                    return self.reply(200, {"id": "j1", **jobs["j1"]})
                self.reply(204)
            do_GET = do_POST = do_DELETE = handle_it
            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}", log

    def test_browser_reads_pages_the_plain_fetch_cannot(self):
        base, seen = self.serve({
            "/blocked": (403, "text/html", b"<p>robots go away</p>"),
            "/app": (200, "text/html", b"<div id=root></div><script>render()</script>"),
            "/fine": (200, "text/html", ("<p>" + "plenty of text " * 40 + "</p>").encode()),
            "/short.txt": (200, "text/plain", b"v1.2"),
            "/inside": (403, "text/html", b""),
            "/dud": (403, "text/html", b""),
            "/wall": (403, "text/html", b""),
        })
        PRICE = "The price is $459.99. " + "It is a big black tower. " * 20
        def done(text, visited=(), links=()):
            return {"status": "completed", "result": {
                "page": {"url": visited[-1] if visited else base, "text": text,
                         "links": [{"text": "the  manual", "url": u} for u in links]},
                "visited_urls": list(visited)}}
        jev, log = self.jev({
            base + "/blocked": done(PRICE, links=["https://ex.org/manual", "ftp://x/y"]),
            base + "/app": done("Rendered: 5,471 pieces. " + PRICE),
            base + "/wall": done("example.org Performing security verification. " * 9),
            base + "/inside": done("router admin password", visited=[base + "/inside", "http://10.0.0.1/"]),
            base + "/dud": {"status": "failed", "error": "Browser worker failed", "result": None},
        })
        with mock.patch.dict(os.environ, {"ELVES_READER_TOKEN": "tok"}):
            reader = webtools.Reader.of({"reader_url": jev, "reader_pages": 5})
        self.assertIsNone(webtools.Reader.of({}))
        s = webtools.Session(base, reader)
        real = webtools.check_url
        def check(u):  # the test servers are local; 10.x stays private
            return u if u.startswith("http://127.0.0.1") else real(u)
        with mock.patch.object(webtools, "check_url", check), mock.patch.object(webtools.time, "sleep"):
            self.assertEqual(s.open(base + "/blocked"),
                             PRICE.strip() + "\n\nLinks on the page:\n- [the manual](https://ex.org/manual)")
            self.assertTrue(s.open(base + "/app").startswith("Rendered: 5,471 pieces"))
            self.assertTrue(s.open(base + "/fine").startswith("plenty"))  # no browser needed
            self.assertEqual(s.open(base + "/short.txt"), "v1.2")  # short, but not a web page
            self.assertIsNone(s.open(base + "/inside"))
            self.assertIsNone(s.open(base + "/dud"))
            self.assertIsNone(s.open(base + "/wall"))  # a bot check's page is not the page
            self.assertIsNone(s.open(base + "/blocked2"))  # 404: gone, not worth a browser
            posts = [b["url"] for m, p, b in log if m == "POST" and p == "/v1/jobs"]
            self.assertEqual(posts, [base + p for p in ("/blocked", "/app", "/inside", "/dud", "/wall")])
            self.assertFalse(reader.available())  # five reads for this task, all used
            self.assertIsNone(s.open(base + "/blocked?again"))
        job = next(b for m, p, b in log if m == "POST")
        self.assertEqual((job["isolate_browser"], job["max_steps"]), (True, 6))
        self.assertIn("Do not follow links", job["goal"])
        self.assertEqual(sum(m == "DELETE" for m, _, _ in log), 5)
        self.assertIn("bot check stopped the browser too", s.errors[base + "/wall"])  # nothing left in the service
        self.assertEqual(s.browsed, {base + "/blocked": "HTTP 403",
                                     base + "/app": "no readable text (it may need JavaScript)"})
        self.assertIn("not on the public internet", s.errors[base + "/inside"])
        self.assertIn("HTTP 403; in the browser: the browser got nothing (failed", s.errors[base + "/dud"])
        self.assertEqual(s.errors[base + "/blocked2"], "HTTP 404")
        self.assertIn("ex.org/manual", s.seen)  # its links can be followed and cited
        rec = research.record(s, {base + "/blocked": ["- n"]}, 0, research.Links([], [], [], [], []), [], None)
        self.assertIn(f"Read in the browser, because the plain fetch got HTTP 403: <{base}/blocked>", rec)
        # A probe for whether a link is alive never uses the browser.
        s2 = webtools.Session(base, webtools.Reader(jev, "tok"))
        with mock.patch.object(webtools, "ALLOW_PRIVATE", True):
            self.assertFalse(s2.exists(base + "/blocked"))
        self.assertEqual(s2.reader.left, 4)
        # The token stays out of what agents and their checks are given.
        with mock.patch.dict(os.environ, {"ELVES_READER_TOKEN": "tok"}):
            self.assertNotIn("ELVES_READER_TOKEN", backends.environ({}, None))

    def test_html_becomes_text_with_links(self):
        text = webtools.html_text(
            "<html><head><title>T</title><style>p{}</style><script>evil()</script></head>"
            "<body><h1>Files</h1><p>Get <a href='/pub/a.tar'>the  archive</a> &amp; more"
            "<a href='javascript:x()'>js</a></p><table><tr><td>a</td><td>b</td></tr></table>",
            "https://ex.org/dir/")
        self.assertIn("[the archive](https://ex.org/pub/a.tar)", text)
        self.assertIn("& more", text)
        self.assertIn("a | b", text)
        self.assertNotIn("evil", text)
        self.assertNotIn("p{}", text)
        self.assertNotIn("javascript:", text)
        self.assertEqual(webtools.urls_in("see https://a.org/x/y. and [t](https://b.org/p?q=1), "
                                          "<https://c.org/>; *https://d.org/z*"),
                         ["https://a.org/x/y", "https://b.org/p?q=1", "https://c.org/", "https://d.org/z"])
        self.assertEqual(webtools.norm("HTTP://WWW.A.org/x/#top"), webtools.norm("https://a.org/x"))
        self.assertNotEqual(webtools.norm("https://a.org/x?p=1"), webtools.norm("https://a.org/x"))

    def test_session_searches_and_opens_real_pages(self):
        hits = {"results": [{"title": "3B2  notes", "url": "https://ex.org/3b2", "content": "WE 32100"},
                            {"title": "no url", "content": "x"}]}
        base, seen = self.serve({
            "/search": (200, "application/json", json.dumps(hits).encode()),
            "/page": (200, "text/html; charset=utf-8", b"<p>See <a href='https://ex.org/deep'>deep</a></p>"),
            "/bin": (200, "application/zip", b"PK"),
            "/hop": (302, "text/plain", b"", ("Location", "/page")),
            "/empty": (200, "text/html", b"<script>app()</script>"),
        })
        s = webtools.Session(base)
        self.assertEqual(s.search("3b2 cpu"), [{"title": "3B2 notes", "url": "https://ex.org/3b2", "snippet": "WE 32100"}])
        self.assertIn("q=3b2+cpu&format=json", seen[0])
        with mock.patch.object(webtools, "ALLOW_PRIVATE", True):
            self.assertEqual(s.open(base + "/page"), "See [deep](https://ex.org/deep)")
            s.open(base + "/page")
            self.assertEqual(seen.count("/page"), 1)  # kept, not fetched again
            self.assertIsNone(s.open(base + "/gone"))
            self.assertIsNone(s.open(base + "/bin"))
            self.assertIsNone(s.open(base + "/empty"))
            self.assertTrue(s.open(base + "/hop").startswith("See"))
            self.assertEqual((s.exists(base + "/bin"), s.exists(base + "/gone")), (True, False))
        self.assertEqual(s.errors, {base + "/gone": "HTTP 404",
                                    base + "/empty": "no readable text (it may need JavaScript)"})
        self.assertEqual(s.files, {base + "/bin": "a application/zip file of 2 bytes"})
        self.assertTrue(s.opened(base + "/page/#x") and not s.opened(base + "/bin"))
        self.assertEqual(s.seen, {"ex.org/3b2", "ex.org/deep"})
        down = webtools.Session("http://127.0.0.1:1")
        self.assertEqual(down.search("q"), [])  # a search engine that is down isn't fatal here
        self.assertIn("search: q", down.errors)

    PAGES = {
        "https://loom.example/3b2/": "The 3B2/400 used the WE 32100 CPU at 10 MHz. "
                                     "Software is in https://loom.example/3b2/software/ and "
                                     "old notes at https://loom.example/gone.html",
        "https://loom.example/3b2/software/": "Folders: DMD_Utilities (12 disk images), TCP-IP. "
                                              "Get https://loom.example/3b2/base.img.gz",
        "https://simh.example/": "Open SIMH has a 3B2/400 simulator. Build with make 3b2-400.",
        "https://blog.example/list": "Top ten emulators of all time!",
    }
    RESULTS = {"3b2 emulator": [("Loom 3B2", "https://loom.example/3b2/"), ("Blog", "https://blog.example/list")],
               "simh 3b2": [("Open SIMH", "https://simh.example/"), ("Loom 3B2", "https://loom.example/3b2/")]}

    def read(self, prompt):
        if "Page: https://loom.example/3b2/\n" in prompt:
            return ('- The 3B2/400 has a WE 32100 CPU "used the WE 32100 CPU at 10 MHz"\n'
                    '- It shipped in 1984 "first shipped in 1984"\n'  # not on the page: dropped
                    "FOLLOW:\nhttps://loom.example/3b2/software/\nhttps://evil.example/not-on-page\n")
        if "Page: https://loom.example/3b2/software/" in prompt:
            return '* DMD_Utilities holds 12 disk images “DMD_Utilities (12 disk images)”\n- There is a TCP-IP folder'
        if "Page: https://simh.example/" in prompt:
            return '- Build it with make 3b2-400 "Build with  make 3b2-400"'
        return "NOTHING"

    def test_research_runs_in_stages_and_keeps_only_what_the_pages_say(self):
        web_ = Web(self.RESULTS, self.PAGES, files=["https://loom.example/3b2/base.img.gz"])
        draft = ("The emulator is at https://simh.example/ and images at "
                 "https://loom.example/3b2/base.img.gz. See also https://made-up.example/3b2.zip "
                 "and https://loom.example/gone.html. It runs at 25 MHz.")
        fixed = ("The emulator is at https://simh.example/ and images at "
                 "https://loom.example/3b2/base.img.gz. It runs at 25 MHz.")
        final = fixed.replace("25 MHz", "10 MHz (https://loom.example/3b2/)")
        m = Model(plan="1. 3b2 emulator\n- \"simh 3b2\"\n", pick="1, 3, 2", read=self.read,
                  write=draft, fix=[fixed, final],
                  check=["- \"It runs at 25 MHz\": the notes say 10 MHz", "OK"])
        out = research.run("Task:\nwhere is the 3b2 emulator?", "where is the 3b2 emulator?",
                           m, m, web_, research.Opts(max_pages=5), checker="qwen")
        stages = [s for s, _ in m.calls]
        self.assertEqual(stages, ["plan", "pick", "read", "read", "read", "read", "write", "fix", "check", "fix", "check"])
        self.assertEqual(web_.searches, ["3b2 emulator", "simh 3b2"])
        self.assertIn("1. Loom 3B2\n   https://loom.example/3b2/", m.calls[1][1])
        self.assertIn("3. Open SIMH", m.calls[1][1])  # results are merged without repeats
        # The link the first page pointed to was read next, ahead of the other results; the
        # one that wasn't on the page was not followed.
        self.assertEqual(list(web_.pages), ["https://loom.example/3b2/", "https://loom.example/3b2/software/",
                                            "https://simh.example/", "https://blog.example/list"])
        notes = m.calls[6][1]
        self.assertIn("Source: https://loom.example/3b2/\n- The 3B2/400 has a WE 32100 CPU", notes)
        self.assertNotIn("1984", notes)  # its quote isn't on the page
        self.assertIn("- DMD_Utilities holds 12 disk images", notes)
        self.assertNotIn("There is a TCP-IP folder", notes)
        self.assertNotIn("blog.example", notes.split("Research notes:")[1])
        # Links: the made-up one and the dead one go back; the file is there, so it stays.
        problems = m.calls[7][1]
        self.assertIn("not sources. Remove them and whatever rests only on them:\n- https://made-up.example/3b2.zip", problems)
        self.assertIn("- https://loom.example/gone.html (HTTP 404)", problems)
        self.assertNotIn("- https://loom.example/3b2/base.img.gz", problems)
        self.assertIn("It runs at 25 MHz", m.calls[9][1])  # the checker's finding goes back too
        body, rec = out.split("\n\n---\n")
        self.assertEqual(body, final)
        self.assertIn("2 searches; notes taken from 3 pages (3 notes; 2 more dropped for missing or unmatched quotes)", rec)
        self.assertIn("Read, but nothing useful for the task: <https://blog.example/list>", rec)
        self.assertIn("Couldn't open: <https://loom.example/gone.html> (HTTP 404)", rec)
        self.assertIn("Links in the result: 3. 2 are pages notes were taken from; 1 more were seen "
                      "on a page or in the results and something answers there.", rec)
        self.assertIn("Claim check by qwen: 1 unsupported claim(s) were sent back", rec)
        self.assertNotIn("made up", rec)

    def test_research_requires_valid_sources_and_a_readable_claim_verdict(self):
        web_ = Web(self.RESULTS, self.PAGES)
        bad = "See https://simh.example/ and https://made-up.example/x and https://loom.example/gone.html"
        m = Model(plan="3b2 emulator\nsimh 3b2", pick="none of them", read=self.read, write=bad,
                  fix=bad, check="OK")
        with self.assertRaisesRegex(BackendError, "untraceable citations"):
            research.run("p", "where is it?", m, m, web_, research.Opts())
        m = Model(plan="3b2 emulator", pick="1", read=self.read, write="It is at https://loom.example/3b2/.")
        out = research.run("p", "where?", m, None, Web(self.RESULTS, self.PAGES), research.Opts(min_pages=1))
        self.assertEqual([s for s, _ in m.calls], ["plan", "pick", "read", "read", "write"])  # nothing to fix
        self.assertIn("**Claims were not checked against the notes** (no checker available).", out)
        for reply, why in ((BackendError("local: empty response"), "local: empty response"),
                           ("Looks fine to me!", "no readable verdict")):
            def check(p, s, reply=reply):
                if isinstance(reply, Exception):
                    raise reply
                return reply
            m = Model(plan="3b2 emulator", pick="1", read=self.read, write="It is at https://loom.example/3b2/.")
            with self.assertRaisesRegex(BackendError, why):
                research.run("p", "where?", m, check, Web(self.RESULTS, self.PAGES), research.Opts(min_pages=1))
        # Typographic hyphens and quotes in a model's quote still match the page.
        kept, _, lost = research._notes("- Dated \u201c2026\u201111\u201103\u201d", "", "status (2026-11-03): done")
        self.assertEqual((len(kept), lost), (1, 0))
        page = "Free plan: **120 minutes** per month | see [the pricing page](https://u.example/p) for more. Max 3 files."
        kept, _, lost = research._notes(
            '- a "120 minutes per month"\n- b "see the pricing page for more"\n'
            '- c "Free plan: 120 minutes ... Max 3 files"\n- d "120 hours per month"\n- e "20 minutes"\n- f "..."',
            page, page)
        self.assertEqual(([k[2] for k in kept], lost), (["a", "b", "c"], 3))  # whole words, in order

    def test_thin_research_is_refused_and_no_research_is_allowed_only_if_optional(self):
        # One useful page, minimum two: further results are tried, and then it is an error.
        m = Model(plan="3b2 emulator", pick="1", read=lambda p: self.read(p) if "3b2/\n" in p else "NOTHING")
        web_ = Web({"3b2 emulator": self.RESULTS["3b2 emulator"]}, {k: v for k, v in self.PAGES.items()
                                                                     if "software" not in k})
        with self.assertRaises(BackendError) as cm:
            research.run("p", "where?", m, None, web_, research.Opts())
        self.assertIn("useful notes from 1 page(s), minimum 2 (1 searches, 3 pages tried, 1 failed)", str(cm.exception))
        self.assertIn("https://blog.example/list", web_.pages)  # the result it hadn't picked
        self.assertNotIn("write", [s for s, _ in m.calls])
        m = Model(plan="NONE")
        self.assertIsNone(research.run("p", "explain TCP", m, None, Web({}, {}), research.Opts()))
        # A task that must use the web searches for the task's own words when no plan comes back,
        m = Model(plan="None.", pick="1", read="NOTHING")
        web_ = Web({}, {})
        with self.assertRaises(BackendError):
            research.run("p", "latest  sqlite release", m, None, web_, research.Opts(), must=True)
        self.assertEqual(web_.searches, ["latest sqlite release"])
        # and a task that names its own pages has them read first, and may cite them.
        pages = {"https://github.example/me/app": "An app. Uses floppies from https://loom.example/3b2/software/"}
        m = Model(plan="NONE", read='- It uses floppies "Uses floppies from"',
                  write="Per https://github.example/me/app it uses floppies.")
        out = research.run("p", "read https://github.example/me/app and report", m, None,
                           Web({}, pages), research.Opts(min_pages=1), must=True)
        self.assertIn("Links in the result: 1. 1 are pages notes were taken from.", out)

    def test_followed_links_leave_room_for_the_results(self):
        pages = {f"https://a.example/{i}": "page " + " ".join(f"https://a.example/{i}{j}" for j in "abc")
                 for i in range(1, 4)}
        pages |= {f"https://a.example/{i}{j}": "deep" for i in range(1, 4) for j in "abc"}
        m = Model(plan="q", pick="1,2,3", write="done",
                  read=lambda p: ('- a fact "page"\nFOLLOW:\n' + "\n".join(webtools.urls_in(p.split("\n\n", 2)[2]))
                                  if "\n\npage " in p else '- deep "deep"'))
        web_ = Web({"q": [(f"R{i}", f"https://a.example/{i}") for i in range(1, 4)]}, pages)
        research.run("p", "t", m, None, web_, research.Opts(max_pages=6))
        got = list(web_.pages)
        self.assertEqual(len(got), 5)  # two followed links at most (6 // 3), and every result
        self.assertEqual(sorted(u for u in got if u[-1].isdigit()), [f"https://a.example/{i}" for i in range(1, 4)])
        self.assertEqual(got[1][:-1], "https://a.example/1")  # a followed link is read right away

    def test_long_pages_are_read_in_parts(self):
        page = "alpha fact here. " + "x" * 100 + " omega fact there. " + "y" * 300
        m = Model(plan="q", pick="1", read=["- a \"alpha fact here\"", "- o \"omega fact there\"\n- wrong part \"alpha fact here\""],
                  write="done")
        research.run("p", "t", m, None, Web({"q": [("T", "https://l.example/")]}, {"https://l.example/": page}),
                     research.Opts(min_pages=1, page_chars=110, page_parts=2))
        reads = [p for s, p in m.calls if s == "read"]
        self.assertEqual(len(reads), 2)  # two parts read, the rest of the page left
        self.assertIn("(part 2 of 4)", reads[1])
        notes = m.calls[-1][1]
        self.assertIn("- o \"omega fact there\"", notes)
        self.assertNotIn("wrong part", notes)  # a quote must be in the part being read

    def test_the_dispatcher_researches_with_a_local_model_that_can_search(self):
        self.cfg["backends"]["local"].update(search_url="http://127.0.0.1:8888", min_pages=1, max_pages=3)
        self.cfg["backends"]["local_vision"] = {"type": "openai_compat"}
        self.cfg["backends"]["local"]["check_with"] = "local_vision"
        self.cfg["roles"]["local_review"] = "local_vision"  # the ordinary review of auto tasks
        self.assertTrue(policy.local_search(self.cfg, "local"))
        self.assertFalse(policy.local_search(self.cfg, "claude_api"))
        self.assertFalse(policy.local_search(self.cfg, None))
        self.assertEqual(research.Opts.of(self.cfg["backends"]["local"]).max_pages, 3)
        m = Model(plan=["3b2 emulator", "NONE", "NONE"], pick="1", read=self.read,
                  write="It is at https://loom.example/3b2/.")
        local = Fake(lambda p, s: m(p, s) if s != "Complete the task fully and return only the finished result."
                     else "TCP is a protocol.")
        checker = Fake(lambda p, s: "OK" if "checking a research result" in s else "PASS")
        made = []
        def session(url, reader=None):
            made.append(url)
            return Web(self.RESULTS, self.PAGES)
        researched = db.add_task(self.conn, "where is the 3b2 emulator?", tier="local")
        plain = db.add_task(self.conn, "explain TCP", tier="local")
        with mock.patch.object(webtools, "Session", session):
            night = self.night(3, local=local, local_vision=checker)
            night.run()
        self.assertEqual(made, ["http://127.0.0.1:8888"] * 2)
        out = open(db.get(self.conn, researched)["result_path"]).read()
        self.assertIn("It is at https://loom.example/3b2/.\n\n---\n*night-elves research record", out)
        self.assertIn("Claim check by local_vision: every claim was found in the notes.", out)
        self.assertEqual(len(checker.calls), 1)
        out = open(db.get(self.conn, plain)["result_path"]).read()
        self.assertIn("TCP is a protocol.\n\n---\n*night-elves: the model judged that this task needed no web research", out)
        # Web tasks: Claude first while it has allowance; without it, the local model, and
        # there "no research needed" isn't an option.
        first = db.add_task(self.conn, "latest news")
        db.update(self.conn, first, needs="web")
        self.night(3).run()
        self.assertEqual(db.get(self.conn, first)["backend"], "claude_api")
        self.cfg["budget"]["conserve_night_cap_usd"] = 0.0
        self.cfg["backends"]["claude_cli"]["window"] = [1, 2]
        later = db.add_task(self.conn, "more news about the 3b2")
        db.update(self.conn, later, needs="web")
        with mock.patch.object(webtools, "Session", lambda url, reader=None: Web({"more news about the 3b2": self.RESULTS["3b2 emulator"]}, self.PAGES)):
            self.night(3, hour=9, local=local, local_vision=checker).run()
        t = db.get(self.conn, later)
        self.assertEqual((t["status"], t["backend"]), ("done", "local"))
        self.assertIn("night-elves research record", open(t["result_path"]).read())
        # Research that comes up thin fails the attempt, like any backend error.
        self.cfg["backends"]["local"]["min_pages"] = 3
        thin = db.add_task(self.conn, "where is the 3b2 emulator, again?", tier="local")
        m.replies["plan"] = ["3b2 emulator"]
        with mock.patch.object(webtools, "Session", lambda url, reader=None: Web(self.RESULTS, {})):
            self.night(3, hour=9, local=local, local_vision=checker).run()
        t = db.get(self.conn, thin)
        self.assertEqual((t["status"], t["attempts"]), ("queued", 1))
        self.assertIn("research came up too thin", t["last_error"])

    def test_extra_request_fields_reach_the_local_server(self):
        b = backends.OpenAICompat("l", {"model": "m", "base_url": "http://x/v1",
                                        "extra": {"reasoning_effort": "high"}})
        reply = {"choices": [{"message": {"content": "hi"}}]}
        with mock.patch.object(backends, "_post", return_value=reply) as post:
            self.assertEqual(b.run("q").text, "hi")
        self.assertEqual(post.call_args[0][2]["reasoning_effort"], "high")

class CeilingTests(Base):
    def api(self, replies, **cfg):
        b = backends.AnthropicAPI("claude_api", {"model": "m", "price_in": 4.0, "price_out": 20.0,
                                                 "server_tools": ["web_search"], **cfg})
        bodies = []
        def post(url, headers, body, timeout):
            bodies.append(json.loads(json.dumps(body)))
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return b, bodies, mock.patch.object(backends, "_post", side_effect=post), \
            mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"})

    @staticmethod
    def turn(stop, text=None, tin=100_000, tout=1000):
        content = [{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}}]
        if text:
            content.append({"type": "text", "text": text})
        return {"stop_reason": stop, "content": content,
                "usage": {"input_tokens": tin, "output_tokens": tout}}

    def test_a_paused_turn_at_the_limit_is_finished_without_tools(self):
        # Each turn costs $0.42. Limit $0.80: the second pause is past it.
        b, bodies, post, env = self.api([self.turn("pause_turn"), self.turn("pause_turn"),
                                         self.turn("end_turn", "what I found")])
        with post, env:
            res = b.run("research this", budget_usd=0.80)
        self.assertEqual(len(bodies), 3)
        self.assertIn("tools", bodies[1])  # under the limit: carried on with its tools
        self.assertNotIn("tools", bodies[2])
        self.assertEqual([m["role"] for m in bodies[2]["messages"]],
                         ["user", "assistant", "assistant", "user"])
        self.assertEqual(bodies[2]["messages"][-1]["content"], backends.WRAP_UP)
        self.assertAlmostEqual(res.usd, 1.26)
        self.assertTrue(res.text.startswith("what I found\n\n---\n*night-elves: stopped at this "
                                            "task's spending limit ($1.26 used in this call)"))

    def test_under_the_limit_or_without_one_nothing_changes(self):
        for budget in (5.0, None):
            b, bodies, post, env = self.api([self.turn("pause_turn"), self.turn("end_turn", "done")])
            with post, env:
                res = b.run("q", budget_usd=budget)
            self.assertEqual(res.text, "done")
            self.assertIn("tools", bodies[1])
            self.assertEqual(len(bodies[1]["messages"]), 2)

    def test_a_failure_after_billed_turns_still_records_them(self):
        b, bodies, post, env = self.api([self.turn("pause_turn"), BackendError("network")])
        with post, env, self.assertRaises(backends.SpentError) as cm:
            b.run("q", budget_usd=5.0)
        self.assertAlmostEqual(cm.exception.result.usd, 0.42)
        b, bodies, post, env = self.api([self.turn("pause_turn"), self.turn("end_turn")])
        with post, env, self.assertRaises(backends.SpentError) as cm:  # wrapped up, but no text
            b.run("q", budget_usd=0.10)
        self.assertAlmostEqual(cm.exception.result.usd, 0.84)

    def test_each_call_gets_what_is_left_and_a_spent_task_fails_once(self):
        self.cfg["budget"]["max_usd_per_task"] = 1.2
        tid = db.add_task(self.conn, "hard one", tier="frontier")
        night = self.night(20, claude_api=Fake("answer", usd=0.5))
        self.assertEqual(night.call("claude_api", tid, "execute", "p", None), "answer")
        self.assertAlmostEqual(self.fakes["claude_api"].budget_usd, 1.2)
        night.call("claude_api", tid, "execute", "p", None)
        self.assertAlmostEqual(self.fakes["claude_api"].budget_usd, 0.7)
        night.call("claude_api", tid, "execute", "p", None)  # $1.50 used: over, as a call can be
        with self.assertRaises(backends.CeilingError) as cm:
            night.call("claude_api", tid, "execute", "p", None)
        self.assertIn("$1.50 of API credit used, limit $1.20", str(cm.exception))
        self.assertEqual(len(self.fakes["claude_api"].calls), 3)  # the fourth was never sent
        night.call("local", tid, "execute", "p", None)  # other backends aren't limited
        self.assertIsNone(self.fakes["local"].budget_usd)
        stats = night.run()  # no retries: the task fails outright, and says why
        t = db.get(self.conn, tid)
        self.assertEqual((stats["failed"], stats["retried"], t["status"], t["attempts"]), (1, 0, "failed", 0))
        self.assertIn("per-task spending limit", t["last_error"])
        db.requeue(self.conn, tid)  # running it again starts a fresh limit
        self.assertEqual(db.get(self.conn, tid)["budget_from"][:2], "20")
        db.update(self.conn, tid, budget_from="2026-11-20T02:00:01Z")  # on this test's clock
        self.assertEqual(db.task_usd(self.conn, tid), 0.0)
        self.assertEqual(self.night(20, claude_api=Fake("again", usd=0.5)).run()["done"], 1)
        self.cfg["budget"]["max_usd_per_task"] = 0  # 0 turns the limit off
        other = db.add_task(self.conn, "x", tier="frontier")
        night = self.night(20, claude_api=Fake("a", usd=50.0))
        night.call("claude_api", other, "execute", "p", None)
        night.call("claude_api", other, "execute", "p", None)
        self.assertIsNone(self.fakes["claude_api"].budget_usd)

class PushTests(Base):
    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                              capture_output=True, text=True, check=True).stdout.strip()

    def setUp(self):
        super().setUp()
        from elves import push
        self.push = push
        self.remote = os.path.join(self.tmp, "remote.git")
        self.git("init", "-q", "--bare", "-b", "main", self.remote)
        seed = os.path.join(self.tmp, "seed")
        self.git("clone", "-q", self.remote, seed)
        open(os.path.join(seed, "a.txt"), "w").write("1\n")
        self.git("add", "a.txt", cwd=seed)
        self.git("commit", "-qm", "one", cwd=seed)
        self.git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.work = os.path.join(self.tmp, "work", "1")
        os.makedirs(self.work)
        self.clone = os.path.join(self.work, "app")
        self.git("clone", "-q", self.remote, self.clone)
        self.git("remote", "set-url", "origin", "https://github.com/jsherman999/app.git", cwd=self.clone)
        open(os.path.join(self.clone, "a.txt"), "w").write("2\n")
        self.git("commit", "-qam", "two", cwd=self.clone)
        self.cfg["push"]["owners"] = ["jsherman999"]

    def run_push(self, target="jsherman999/app@main", answer="PUSH: app main\nSTATUS: DONE"):
        from pathlib import Path
        with mock.patch.object(self.push, "DEST", self.remote):  # instead of GitHub
            return self.push.run(self.cfg, Path(self.work), target, answer, dict(os.environ))

    def test_a_requested_push_goes_from_the_host(self):
        note = self.run_push()
        self.assertIn("Pushed `main` to jsherman999/app", note)
        self.assertEqual(self.git("--git-dir", self.remote, "log", "-1", "--format=%s", "main"), "two")

    def test_hooks_in_the_agents_clone_never_run_on_the_host(self):
        hook = os.path.join(self.clone, ".git", "hooks", "pre-push")
        flag = os.path.join(self.tmp, "hook-ran")
        open(hook, "w").write(f"#!/bin/sh\ntouch {flag}\n")
        os.chmod(hook, 0o755)
        self.git("config", "core.fsmonitor", f"touch {flag}", cwd=self.clone)
        self.assertIn("Pushed", self.run_push())
        self.assertFalse(os.path.exists(flag))

    def test_a_clone_with_its_git_dir_beside_it_is_pushed(self):
        # What agents do in the sandbox, where nothing may be written under a .git folder.
        apart = os.path.join(self.work, "app.gitdir")
        os.rename(os.path.join(self.clone, ".git"), apart)
        open(os.path.join(self.clone, ".git"), "w").write("gitdir: ../app.gitdir\n")
        self.assertEqual(self.git("log", "-1", "--format=%s", cwd=self.clone), "two")
        self.assertIn("Pushed `main` to jsherman999/app", self.run_push())
        self.assertEqual(self.git("--git-dir", self.remote, "log", "-1", "--format=%s", "main"), "two")

    def test_a_git_dir_outside_the_workspace_is_not_used(self):
        outside = os.path.join(self.tmp, "elsewhere.git")
        os.rename(os.path.join(self.clone, ".git"), outside)
        open(os.path.join(self.clone, ".git"), "w").write(f"gitdir: {outside}\n")
        self.assertIn("not a git clone", self.run_push())
        open(os.path.join(self.clone, ".git"), "w").write("not a pointer\n")
        self.assertIn("not a git clone", self.run_push())
        self.assertEqual(self.git("--git-dir", self.remote, "log", "-1", "--format=%s", "main"), "one")

    def test_pushes_that_are_not_allowed(self):
        self.assertIn("No explicit push target", self.run_push(target=None))
        self.assertIn("does not match", self.run_push(target="jsherman999/other@main"))
        self.assertIn("does not match", self.run_push(target="jsherman999/app@dev"))
        self.assertIn("Expected one PUSH", self.run_push(answer="PUSH: app main\nPUSH: app feature"))
        self.assertIn("no PUSH line", self.run_push(answer="STATUS: DONE"))
        self.assertIn("outside the workspace", self.run_push(answer="PUSH: ../.. main"))
        self.assertIn("not a valid branch", self.run_push(answer="PUSH: app ..bad"))
        self.cfg["push"]["owners"] = ["someone-else"]
        self.assertIn("not under an owner", self.run_push())
        self.cfg["push"]["owners"] = []
        self.assertIn("Pushes are off", self.run_push())
        self.assertEqual(self.git("--git-dir", self.remote, "log", "-1", "--format=%s", "main"), "one")

    def test_a_non_fast_forward_push_is_refused(self):
        self.git("reset", "-q", "--hard", "HEAD~1", cwd=self.clone)
        open(os.path.join(self.clone, "b.txt"), "w").write("x\n")
        self.git("add", "b.txt", cwd=self.clone)
        self.git("commit", "-qm", "other", cwd=self.clone)
        self.run_push()  # fast-forward from one: fine
        self.git("reset", "-q", "--hard", "HEAD~1", cwd=self.clone)
        open(os.path.join(self.clone, "c.txt"), "w").write("y\n")
        self.git("add", "c.txt", cwd=self.clone)
        self.git("commit", "-qm", "diverged", cwd=self.clone)
        self.assertIn("failed", self.run_push())
        self.assertEqual(self.git("--git-dir", self.remote, "log", "-1", "--format=%s", "main"), "other")
