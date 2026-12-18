"""Regression tests for the Studio queue. No live services or credentials."""
import json
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

from test_elves import Base, Fake, at
from elves import backends, config, db, notify, push, verify
from elves.backends import Command

DONE = "STATUS: DONE\nCHECK: test -d ."


class RoutingTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["github"].update(owner="sample-owner", inventory_command="python3 list_public.py")
        self.cfg["backends"].update(worker={"type": "command", "session_args": ["-s", "{session}"]},
                                    manager={"type": "command"})
        self.cfg["roles"].update(local_agent="worker", agent="", agent_review="manager")

    def test_claude_json_error_outranks_stderr_even_on_last_attempt(self):
        output = json.dumps({"type": "result", "is_error": True, "subtype": "success",
                             "result": "Failed to authenticate: this login reached its time limit "
                                       "and cannot be renewed. Run `claude auth login`."})
        code = ("import sys; print('Sandboxed commands cannot read SSH credentials',file=sys.stderr); "
                f"print({output!r}); print('trailing log'); sys.exit(1)")
        claude = Command("claude_agent", {"argv": [sys.executable, "-c", code], "output": "claude-json"})
        self.cfg["backends"]["claude_agent"] = dict(claude.c, type="command")
        self.cfg["roles"].update(agent="claude_agent", local_agent="")
        one, two = [db.add_task(self.conn, p, tier="agent") for p in ("do one", "do two")]
        db.update(self.conn, one, attempts=2, run_after="2026-11-03T01:30:00Z")
        night = self.night(3, claude_agent=claude)
        stats = night.run()
        t = db.get(self.conn, one)
        self.assertEqual((t["status"], t["attempts"], t["run_after"]),
                         ("queued", 2, "2026-11-03T02:30:00Z"))
        self.assertIn("claude auth login", t["last_error"])
        self.assertNotIn("SSH", t["last_error"])
        self.assertEqual(night.down, {"claude_agent"})
        self.assertEqual(db.get(self.conn, two)["attempts"], 0)
        self.assertEqual(db.runs_since(self.conn, "claude_agent", night.run_start), 0)
        digest = notify.digest(self.cfg, self.conn, stats["run_start"], at(3)())
        self.assertIn(f"#{one} queued", digest)
        self.assertIn("claude auth login", digest)

    def test_error_events_cannot_masquerade_as_success(self):
        for kind, payload in [
            ("claude-json", dict(type="result", subtype="error_max_turns", errors=["turn limit"])),
            ("cmd-json", dict(type="result", subtype="error", error="failed")),
            ("codex-json", dict(type="turn.failed", error={"message": "failed"})),
        ]:
            command = Command("model", {"argv": [sys.executable, "-c", f"print({json.dumps(payload)!r})"],
                                        "output": kind})
            with self.assertRaises(backends.SpentError):
                command.run("test")
        self.assertTrue(backends.parse_output("claude-json", "[]\nnoise").error)
        self.assertEqual(backends.parse_output("opencode-json", '[]\n{"type":"text","part":{"text":"ok"}}').text, "ok")

    def test_prevent_claim_after_an_edit_during_classification(self):
        self.cfg["roles"]["classifier"] = "local"
        tid = db.add_task(self.conn, "write a script")
        def edited(*args):
            db.change(self.conn, tid, prompt="explain a term", tier="local")
            return "AGENT"
        worker = Fake()
        self.night(3, local=Fake(edited), worker=worker).run()
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["tier"], t["needs"]), ("queued", "local", None))
        self.assertFalse(worker.calls)

    def test_identity_survives_resume_and_review_and_never_authorizes_push(self):
        tid = db.add_task(self.conn, "list my public repos", tier="agent")
        replies = iter(["STATUS: INCOMPLETE\nCHECK: none", DONE])
        worker, manager = Fake(lambda *_: next(replies)), Fake("PASS")
        with patch.object(verify, "run_check", return_value=(0, "")), patch.object(push, "_one") as send:
            self.night(3, worker=worker, manager=manager).run()
            send.assert_not_called()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")
        self.assertEqual(len(worker.calls), 2)
        self.assertIsNone(worker.calls[1][1])
        for prompt, system in worker.calls + manager.calls:
            self.assertIn("sample-owner", prompt)
        for prompt, system in worker.calls:
            self.assertIn("list_public.py", (system or "") + prompt)
            self.assertIn("No GitHub writes", (system or "") + prompt)
        task = db.add_task(self.conn, "make a pie chart", tier="agent")
        self.assertEqual(self.night(3)._brief(db.get(self.conn, task)), "make a pie chart")

    def test_unauthorized_push_stops_after_one_call_and_is_never_done(self):
        for answer in ("BLOCKED: PUSH_TARGET\nSTATUS: INCOMPLETE\nCHECK: none",
                       "PUSH: repo main\n" + DONE):
            tid = db.add_task(self.conn, "update my GitHub projects and push", tier="agent")
            worker, manager = Fake(answer), Fake("PASS")
            with patch.object(push, "run") as send:
                self.night(4, worker=worker, manager=manager).run()
                send.assert_not_called()
            t = db.get(self.conn, tid)
            self.assertEqual((t["status"], len(worker.calls), len(manager.calls)), ("failed", 1, 0))
            self.assertIn("owner/repo@branch", t["last_error"])
            self.assertIn("not accepted", Path(t["result_path"]).read_text())

    def test_second_reviewer_gets_a_turn_before_stand_in(self):
        self.cfg["backends"].update(gemini={"type":"command"}, spare={"type":"command"})
        self.cfg["roles"].update(second_opinion=["manager","gemini"], stand_in="spare")
        tid = db.add_task(self.conn, "write a poem")
        first, second, spare = Fake("uncertain"), Fake("PASS"), Fake("PASS")
        self.night(4, manager=first, gemini=second, spare=spare).run()
        self.assertEqual([len(x.calls) for x in (first, second, spare)], [1, 1, 0])
        self.assertEqual(db.get(self.conn, tid)["status"], "done")

    def test_result_is_separate_from_workspace_and_excludes_caches(self):
        tid = db.add_task(self.conn, "write a file", tier="agent")
        work = Path(self.cfg["paths"]["work"]) / str(tid)
        (work / ".cache").mkdir(parents=True)
        (work / ".cache" / "hidden-log").write_text("ignored")
        (work / "owner.txt").write_text("sample-owner")
        with patch.object(verify, "run_check", return_value=(0, "")):
            self.night(4, worker=Fake(DONE), manager=Fake("PASS")).run()
        self.assertEqual((work / "owner.txt").read_text(), "sample-owner")
        result = Path(db.get(self.conn, tid)["result_path"])
        self.assertEqual(result, Path(self.tmp) / f"{tid}.md")
        self.assertIn("owner.txt", result.read_text())
        self.assertNotIn("hidden-log", result.read_text())

    def test_commands_get_real_working_directory(self):
        with patch.dict(os.environ, GH_TOKEN="hidden", GITHUB_TOKEN="hidden", SSH_AUTH_SOCK="hidden"):
            self.assertFalse({"GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK"} & backends.environ({}, None).keys())
        self.assertEqual(Command("test", {"argv": [sys.executable, "-c",
            "import os; print(os.environ['PWD'])"]}).run("hi", cwd=self.tmp).text,
            str(Path(self.tmp).resolve()))

    def test_studio_models_and_benchmark_use_their_own_providers(self):
        root = Path(__file__).resolve().parents[1]
        example = config.load(str(root / "config.example.toml"))
        oc = root / "opencode.example.json"
        bench = runpy.run_path(str(root / "scripts" / "agent-bench.py"))
        for name, expected, port, ctx in (("inkling_trial", "inkling", 8766, 131072),
                                          ("qwen4_agent", "qwen4", 18946, 65536),
                                          ("nano_agent", "studio-nano", 18947, 65536)):
            b = example["backends"][name]
            b["env"]["OPENCODE_CONFIG"] = str(oc)
            model = b["argv"][bench["model_index"](b["argv"])].split("/", 1)[1]
            entry = json.loads(oc.read_text())["providers"][expected]["models"][model]
            self.assertEqual(entry["limit"], {"context": ctx, "output": 16384})
            provider = bench["prepare_opencode"](b, [(model, ctx)], Path(self.tmp))
            self.assertEqual(provider, expected)
            entry = json.loads((Path(self.tmp) / "opencode.json").read_text())["providers"][provider]
            self.assertIn(model, entry["models"])
            self.assertEqual(entry["settings"]["baseURL"], f"http://127.0.0.1:{port}/v1")
        for name in ("qwen4", "qwen4_research"):
            backend = example["backends"][name]
            self.assertEqual(backend["model"], "qwen4-35b-a3b")
            self.assertEqual(backend["base_url"], "http://127.0.0.1:18946/v1")
        self.assertTrue(example["backends"]["qwen4"]["vision"])

    def test_opencode_title_and_session_id_survive_retry(self):
        self.cfg["backends"]["worker"].update(
            session_args=["--session", "ses_{session_hex}", "--title", "Night Elves #{task_id}"])
        tid = db.add_task(self.conn, "fix a bug", tier="agent")
        replies = iter(["STATUS: INCOMPLETE\nCHECK: none", DONE])
        worker = Fake(lambda *_: next(replies))
        with patch.object(verify, "run_check", return_value=(0, "")):
            self.night(4, worker=worker, manager=Fake("PASS")).run()
        self.assertEqual(len(worker.calls), 2)
        self.assertEqual(worker.args[2:], ["--title", f"Night Elves #{tid}"])
        self.assertRegex(worker.args[1], "^ses_[0-9a-f]{32}$")
