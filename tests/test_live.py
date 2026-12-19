"""The live workflow on a running task's page: the step it is at, and its session log."""
import hashlib, hmac, json, os, re, sys, threading, time, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock
from test_elves import Base, Fake, at
from elves import backends, db, live, pages, web, workflow
from elves.backends import Result

TOKEN = "s3cret-token-123456"


class StageTests(Base):
    def stages_seen(self, tid):
        """A reply that notes the step the task was at when the backend was called."""
        seen = []
        def reply(prompt, system):
            row = db.get(self.conn, tid)
            seen.append((json.loads(row["stage"])["node"], row["status"]))
            return "PASS\nfine" if system and "reviewing" in system else "an answer"
        return seen, reply

    def test_written_answer_moves_through_its_boxes_and_logs_the_session(self):
        tid = db.add_task(self.conn, "explain TCP")
        seen, reply = self.stages_seen(tid)
        n = self.night(18, local=Fake(reply), claude_api=Fake(reply, usd=0.1))
        n.run()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")
        # pace mode: Claude plans for the local model (the local box), then reviews the answer
        self.assertEqual(seen, [("local_answer", "planning"), ("local_answer", "running"),
                                ("review", "review")])
        self.assertIsNone(db.get(self.conn, tid)["stage"])  # no run is working on it now
        where = live.stage(db.get(self.conn, tid))
        self.assertEqual((where["node"], where["figure"], where["running"]),
                         ("answer_done", "wf2", False))
        text, nxt, skipped = live.read(self.cfg, tid)
        self.assertFalse(skipped)
        for part in ("== Picked up: plan=claude_api, exec=local, review=claude_api",
                     "claude_api: plan call started", "local: execute call finished",
                     "-- local replied --\nan answer", "== claude_api is checking the answer",
                     "== run over: done"):
            self.assertIn(part, text, part)
        # Reading on from where the last read stopped gives only what was added.
        live.event(self.cfg, tid, "later")
        more, after, _ = live.read(self.cfg, tid, nxt)
        self.assertTrue(more.endswith("] later\n") and "Picked up" not in more)
        self.assertEqual(live.read(self.cfg, tid, after)[0], "")

    def test_escalation_and_failures_light_their_own_boxes(self):
        tid = db.add_task(self.conn, "hard one")
        db.update(self.conn, tid, attempts=2)
        seen, reply = self.stages_seen(tid)
        self.night(18, claude_api=Fake(reply, usd=0.1)).run()
        self.assertEqual(seen[0], ("escalate", "running"))
        db.update(self.conn, tid, status="failed")
        self.assertEqual(live.stage(db.get(self.conn, tid))["node"], "answer_failed")
        queued = db.add_task(self.conn, "not started")
        self.assertIsNone(live.stage(db.get(self.conn, queued)))

    def test_agent_task_lights_the_agent_check_and_review_boxes(self):
        self.cfg["backends"].update(local_agent={"type": "command", "argv": ["x"]},
                                    manager={"type": "command", "argv": ["x"]})
        self.cfg["roles"].update(local_agent="local_agent", agent_review="manager", agent_plan="manager")
        tid = db.add_task(self.conn, "build it", tier="agent")
        seen, _ = self.stages_seen(tid)
        def agent(prompt, system):
            seen.append((json.loads(db.get(self.conn, tid)["stage"])["node"], "agent"))
            return "made it\nSTATUS: DONE\nCHECK: sh check.sh"
        def manager(prompt, system):
            seen.append((json.loads(db.get(self.conn, tid)["stage"])["node"], "manager"))
            return "PASS\nlooks right" if "checking work" in system else "1. do it\nDone when: it works"
        checks = []
        def check(cmd, work, env, limit, deny):
            checks.append(json.loads(db.get(self.conn, tid)["stage"])["node"])
            return 0, "ok"
        n = self.night(18, local_agent=Fake(agent), manager=Fake(manager))
        with mock.patch("elves.verify.run_check", side_effect=check), \
                mock.patch("elves.dispatcher.commit_workspace", return_value=""):
            n.run()
        self.assertEqual(db.get(self.conn, tid)["status"], "done")
        self.assertEqual(seen, [("agent_local", "manager"), ("agent_local", "agent"),
                                ("agent_review", "manager")])
        self.assertEqual(checks, ["check"])
        log = live.read(self.cfg, tid)[0]
        self.assertIn("night-elves is running the CHECK: sh check.sh", log)
        self.assertIn("check exited 0\nok", log)
        self.assertEqual(live.stage(db.get(self.conn, tid))["node"], "agent_done")

    def test_an_interrupted_run_leaves_no_stage_behind(self):
        tid = db.add_task(self.conn, "x")
        db.update(self.conn, tid, status="running")
        live.set_stage(self.cfg, self.conn, tid, "local_answer", "working", "local")
        self.assertEqual(live.stage(db.get(self.conn, tid))["label"], "working")
        db.requeue_stale(self.conn)
        self.assertIsNone(db.get(self.conn, tid)["stage"])
        with self.assertRaises(ValueError):
            live.set_stage(self.cfg, self.conn, tid, "nowhere")


class StreamTests(Base):
    def test_command_output_reaches_the_log_while_it_runs(self):
        got = []
        cmd = backends.Command("sh", {"argv": [sys.executable, "-u", "-c",
                                               "import time; print('first', flush=True); time.sleep(1.5); print('second')"]})
        t0 = time.monotonic()
        with mock.patch.object(backends, "LIVE_POLL", 0.2):
            res = cmd.run("", live=lambda chunk: got.append((time.monotonic() - t0, chunk)))
        self.assertEqual(res.text, "first\nsecond")
        self.assertEqual("".join(c for _, c in got), "first\nsecond\n")
        self.assertLess(got[0][0], 1.2)  # seen before the command had finished
        self.assertEqual(got[0][1], "first\n")
        # Without a watcher, nothing changes: one wait for the whole command.
        self.assertEqual(cmd.run("").text, "first\nsecond")

    def test_agent_events_become_readable_lines(self):
        s = live.Stream(self.cfg, 7, "opencode-json")
        s('{"type":"text","part":{"type":"text","text":"Looking at the repo"}}\n{"type":"tool_use",')
        s('"part":{"type":"tool","tool":"bash","state":{"status":"completed",'
          '"input":{"command":"ls"},"output":"a.py\\nb.py"}}}\n')
        s('{"item":{"type":"command_execution","command":"pytest","exit_code":0,'
          '"aggregated_output":"2 passed"},"type":"item.completed"}\n')
        s('{"type":"item.completed","item":{"type":"agent_message","text":"All done"}}\n')
        s('{"type":"step_start","part":{"type":"step-start"}}\nplain \x1b[32mgreen\x1b[0m text\n')
        s('{"type":"result","result":"STATUS: DONE"}')
        s.close()
        text = live.read(self.cfg, 7)[0]
        self.assertEqual(text, "Looking at the repo\n$ ls\n  a.py\n  b.py\n$ pytest  (exit 0)\n"
                               "  2 passed\nAll done\nplain green text\n-- final reply --\nSTATUS: DONE\n")

    def test_log_filters_tokens_and_skips_private_events(self):
        with mock.patch.dict(os.environ, {"ELVES_TOKEN": "secret-demo-value"}):
            live.event(self.cfg, 5, "one secret-demo-value")
            live.event(self.cfg, 5, "Authorization: Bearer unrelated-demo-value")
            live.event(self.cfg, 5, "ghs_fakeexample123456789")
        s = live.Stream(self.cfg, 5)
        s('{"type":"item.completed","item":{"type":"reasoning","text":"internal"}}\n')
        s.close()
        text = live.read(self.cfg, 5)[0]
        self.assertEqual(text.count("[redacted]"), 3)
        self.assertNotRegex(text, "demo-value|ghs_|internal")

    def test_a_big_log_keeps_its_end(self):
        with mock.patch.object(live, "MAX_LOG", 3000), mock.patch.object(live, "KEEP_LOG", 1000), \
                mock.patch.object(live, "TAIL", 500):
            for i in range(200):
                live.append(self.cfg, 3, f"line {i:04d}")
            size = live.log_path(self.cfg, 3).stat().st_size
            self.assertLess(size, 3100)
            text, nxt, skipped = live.read(self.cfg, 3)
            self.assertTrue(skipped and text.startswith("line ") and text.endswith("line 0199\n"))
            self.assertEqual(nxt, size)
            self.assertEqual(live.read(self.cfg, 3, size + 50)[1], size)  # cut down meanwhile
        self.assertEqual(live.read(self.cfg, 99), ("", 0, False))


class FigureTests(Base):
    def task(self, **fields):
        tid = db.add_task(self.conn, "build it", tier=fields.pop("tier", "agent"))
        db.update(self.conn, tid, **fields)
        return db.get(self.conn, tid)

    def test_only_the_current_step_is_lit(self):
        cfg = workflow.example()
        cfg["paths"] = self.cfg["paths"]
        t = self.task(status="running")
        live.set_stage(cfg, self.conn, t["id"], "check", "running the CHECK")
        html = workflow.live_figure(cfg, db.get(self.conn, t["id"]))
        self.assertEqual(html.count('class="on '), 1)
        self.assertRegex(html, r'<g data-stage="check" class="on running" tabindex="0" role="button"')
        self.assertIn("Agent tasks", html)
        self.assertEqual(html.count("<svg"), 1)
        self.assertIn("filter:grayscale(1)", html)  # the rest is muted
        self.assertIn("drop-shadow(0 0 7px var(--neon))", html)  # the step glows
        self.assertIn('id=live-log', html)
        for fig, _, _ in workflow.figures(cfg):  # every step is somewhere, once
            self.assertEqual(len(fig.keys), len(set(fig.keys)))
        keys = [k for fig, _, _ in workflow.figures(cfg) for k in fig.keys]
        self.assertEqual(sorted(keys), sorted(live.NODES))
        # The README's files stay plain SVG.
        for fig, _, _ in workflow.figures(cfg):
            self.assertNotIn("data-stage", fig.svg(static=True))
        done = self.task(status="done")
        html = workflow.live_figure(cfg, done)
        self.assertIn('<g data-stage="agent_done" class="on done"', html)
        self.assertIn("Where it ended", html)
        self.assertEqual(workflow.live_figure(cfg, self.task(status="queued")), "")

    def test_task_page_puts_the_running_figure_first(self):
        t = self.task(status="running", tier="auto")
        live.set_stage(self.cfg, self.conn, t["id"], "review", "local is checking", "local")
        t = db.get(self.conn, t["id"])
        detail = {"calls": [], "log": [], "plan": "", "live": workflow.live_figure(self.cfg, t)}
        page = pages.task(t, None, detail=detail)
        self.assertLess(page.index("Where it is now"), page.index("Task details"))
        self.assertIn('data-stage="review" class="on running"', page)
        self.assertIn("local is checking", page)


class EndpointTests(Base):
    def test_live_endpoint_on_the_main_site_and_the_lan_view(self):
        self.cfg["paths"]["db"] = os.path.join(self.tmp, "q.db")
        conn = db.connect(self.cfg["paths"]["db"])
        tid = db.add_task(conn, "watch me", tier="agent")
        db.update(conn, tid, status="running")
        live.set_stage(self.cfg, conn, tid, "agent_local", "local_agent is working", "local_agent")
        live.append(self.cfg, tid, "$ make test")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg, TOKEN))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        cookie = "elves=" + hmac.new(TOKEN.encode(), b"night-elves web session", hashlib.sha256).hexdigest()
        def get(path, headers=None, base=f"http://127.0.0.1:{srv.server_port}"):
            req = urllib.request.Request(base + path, headers=headers or {})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        self.assertEqual(get(f"/t/{tid}/live")[0], 401)
        code, body = get(f"/t/{tid}/live", {"Cookie": cookie})
        self.assertEqual(code, 200)
        d = json.loads(body)
        self.assertEqual((d["status"], d["stage"]["node"], d["stage"]["figure"]),
                         ("running", "agent_local", "wf3"))
        self.assertIn("$ make test", d["text"])
        live.append(self.cfg, tid, "2 passed")
        d2 = json.loads(get(f"/t/{tid}/live?from={d['next']}", {"Cookie": cookie})[1])
        self.assertEqual(d2["text"], "2 passed\n")
        self.assertEqual(get("/t/999/live", {"Cookie": cookie})[0], 404)
        page = get(f"/t/{tid}", {"Cookie": cookie})[1]
        self.assertIn('data-stage="agent_local" class="on running"', page)
        self.assertIn(f"/t/${{id}}/live?from=${{offset}}", page)
        # The read-only listener serves it too, to a signed-in viewer.
        view = ThreadingHTTPServer(("127.0.0.1", 0), web.make_view_handler(self.cfg, "view-token-1234"))
        threading.Thread(target=view.serve_forever, daemon=True).start()
        self.addCleanup(view.shutdown)
        vbase = f"http://127.0.0.1:{view.server_port}"
        self.assertNotIn('"stage"', get(f"/t/{tid}/live", base=vbase)[1])  # the sign-in page
        seen = "elves_view=" + hmac.new(b"view-token-1234", b"night-elves view session",
                                        hashlib.sha256).hexdigest()
        d = json.loads(get(f"/t/{tid}/live", {"Cookie": seen}, base=vbase)[1])
        self.assertEqual(d["stage"]["node"], "agent_local")
        self.assertIn('class="on running"', get(f"/t/{tid}", {"Cookie": seen}, base=vbase)[1])


if __name__ == "__main__":
    unittest.main()
