"""Exercise host publishing with real Git and a local bare destination. No GitHub writes."""
import http.client
import io
import json
import re
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError

from test_elves import Base, Fake
from elves import backends, db, github_app, pages, publish, push, web

TARGET = "alice/demo@main"
DONE = "STATUS: DONE\nCHECK: test -s demo/file"
APP = {"id": 12, "client_id": "example", "owner": {"login": "alice"}, "slug": "night-elves-alice",
       "pem": "-----BEGIN PRIVATE KEY-----\nexample", "client_secret": "not-stored"}


class AppTest(Base):
    def setUp(self):
        super().setUp()
        self.cfg["github"]["owner"] = "alice"
        self.cfg["push"].update(owners=["alice"], github_app=True)
        self.cfg["web"]["public_url"] = "https://studio.example.org"
        self.key = Path(self.tmp) / "private" / "github-app.json"
        p = patch.object(github_app, "path", return_value=self.key)
        p.start()
        self.addCleanup(p.stop)

    def register(self):
        with patch.object(github_app, "api", return_value=APP):
            github_app.register(self.cfg, "code")

    def test_preflight_recovers_and_reports_only_safe_retry_details(self):
        self.register()
        self.enable_services()
        install = dict(account={"login": "alice"}, id=5, app_id=12, permissions=github_app.PERMISSIONS)
        notes = []
        with patch.object(github_app, "jwt", return_value="private"), \
                patch.object(github_app, "build_opener") as opener, patch("time.sleep") as sleep, \
                github_app.report_retries(notes.append):
            request = opener.return_value.open
            request.side_effect = [
                TimeoutError("private"), io.BytesIO(b"private truncated json"),
                io.BytesIO(json.dumps(install).encode()), HTTPError("private", 503, "", {}, None),
                io.BytesIO(b'{"token":"private"}'),
                HTTPError("private", 429, "", {"Retry-After":"3"}, None),
                io.BytesIO(b'{"full_name":"alice/demo","default_branch":"main"}'),
            ]
            self.assertEqual(publish.suggest(self.cfg, "alice/demo"), TARGET)
            self.assertEqual(request.call_count, 7)
            self.assertEqual(sleep.call_args_list, [call(1), call(2), call(1), call(3)])
        self.assertEqual(len(notes), 4)
        self.assertIn("attempt 3 of 3", notes[1])
        self.assertNotIn("private", str(notes))

    def test_limit_retries_and_never_replay_registration_or_permanent_errors(self):
        with patch.object(github_app, "build_opener") as opener, patch("time.sleep") as sleep:
            request = opener.return_value.open
            request.side_effect = ConnectionResetError("private")
            with self.assertRaisesRegex(github_app.AppError, "unreachable"):
                github_app.api("/repos/alice/demo")
            self.assertEqual(request.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
            request.reset_mock()
            sleep.reset_mock()
            with self.assertRaises(github_app.AppError):
                github_app.api("/app-manifests/private/conversions", body={})
            request.assert_called_once()
            for code in (401, 403, 404, 422, 429):
                request.reset_mock()
                request.side_effect = HTTPError("private", code, "private", {"Retry-After": "60"} if code == 429 else {}, None)
                with self.assertRaisesRegex(github_app.AppError, f"HTTP {code}") as raised:
                    github_app.api("/repos/alice/demo")
                self.assertNotIn("private", str(raised.exception))
                request.assert_called_once()
            sleep.assert_not_called()

    def test_transient_git_reads_retry_without_replaying_writes(self):
        failed = subprocess.CompletedProcess([], 128, "", "fatal: Could not resolve host: github.com")
        ok = subprocess.CompletedProcess([], 0, "ok", "")
        for command in ("fetch", "ls-remote", "push"):
            with patch("subprocess.run", side_effect=[failed, ok]), patch("time.sleep") as sleep:
                result = publish._git(self.tmp, command, token="private")
                self.assertEqual(result.returncode, 128 if command == "push" else 0)
                self.assertEqual(sleep.call_count, int(command != "push"))

    def test_interrupted_push_checks_head_before_replaying_reviewed_commit(self):
        oid, ref, saved = "a"*40, "refs/heads/main", "review-1234"
        (publish.store() / saved).mkdir(parents=True)
        def ok(output):
            return subprocess.CompletedProcess([], 0, output, "")
        matched = ok(oid + "\t" + ref)
        failed = subprocess.CompletedProcess([], 128, "", "connection reset by peer")
        refused = subprocess.CompletedProcess([], 1, "", "remote rejected")
        for responses, pushes, verified in [
            ([failed, matched], 1, True), ([failed, ok(""), ok(""), matched], 2, True),
            ([failed, failed], 1, False), ([refused, ok("")], 1, False),
            ([failed, ok("")] * 3, 3, False),
        ]:
            with patch.object(publish, "_git", side_effect=[ok(oid), *responses]) as git, \
                    patch.object(github_app, "token", return_value="private"), patch("time.sleep"):
                if verified:
                    self.assertIn("verified", publish.send(self.cfg, TARGET, oid, saved))
                else:
                    with self.assertRaises(publish.PublishError):
                        publish.send(self.cfg, TARGET, oid, saved)
                self.assertEqual([c.args[1] for c in git.call_args_list], ["rev-parse"] + ["push", "ls-remote"]*pushes)
                for c in git.call_args_list[1::2]:
                    self.assertEqual(c.args[-1], oid + ":" + ref)
                    self.assertNotIn("--force", c.args)

    def test_credentials_and_scope(self):
        self.register()
        self.assertNotIn("not-stored", self.key.read_text())
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(github_app.AppError):
            self.register()
        install = dict(account={"login": "alice"}, id=5, app_id=12, permissions=github_app.PERMISSIONS)
        with patch.object(github_app, "jwt", return_value="signed"), patch.object(github_app, "api") as api:
            api.side_effect = [install, {"token": "single-repo"}]
            self.assertEqual(github_app.token(self.cfg, "demo"), "single-repo")
            self.assertEqual(api.call_args_list[0].args, ("/repos/alice/demo/installation", "signed"))
            api.assert_called_with("/app/installations/5/access_tokens", "signed",
                                   {"repositories": ["demo"], "permissions": {"contents": "write", "workflows": "write"}})
            for bad in [dict(account={"login": "eve"}), dict(app_id=5), dict(suspended_at="today"),
                        dict(permissions={"contents": "write"})]:
                api.side_effect = [{**install, **bad}]
                with self.assertRaises(github_app.AppError):
                    github_app.token(self.cfg, "demo")
        self.key.chmod(0o644)
        with self.assertRaises(github_app.AppError):
            github_app.load(self.cfg)

    def test_suggestion_only_for_one_matching_repo(self):
        with patch.object(github_app, "api", return_value={"full_name": "alice/demo", "default_branch": "stable"}) as api:
            for prompt in ("eve/demo", "alice/one and alice/two"):
                with self.assertRaises(ValueError):
                    publish.suggest(self.cfg, prompt)
            api.assert_not_called()
            self.assertEqual(publish.suggest(self.cfg, "fix https://github.com/alice/demo.git"), "alice/demo@stable")
            api.assert_called_once_with("/repos/alice/demo", None)
        with self.assertRaises(ValueError):
            publish.destination(self.cfg, "eve/demo@main")

    def git(self, repo, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, text=True).strip()

    def clone(self):
        self.cfg["backends"].update(worker={"type": "command"}, manager={"type": "command"})
        self.cfg["roles"].update(local_agent="worker", agent_review="manager", agent="")
        tid = db.add_task(self.conn, "update demo", tier="agent", push_target=TARGET)
        self.work = Path(self.cfg["paths"]["work"]) / str(tid)
        self.env = backends.environ({}, str(self.work))
        self.repo = self.work / "demo"
        self.repo.mkdir(parents=True)
        self.git(self.repo, "init", "-qb", "main", "--separate-git-dir=../demo.gitdir")
        self.git(self.repo, "remote", "add", "origin", "https://github.com/alice/demo.git")
        (self.repo / "file").write_text("first")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "initial")
        self.oid = self.git(self.repo, "rev-parse", "HEAD")
        return tid

    def test_personal_git_ignores_cannot_hide_untracked_files(self):
        self.clone()
        ignore = self.work / "personal-ignore"
        ignore.write_text("untracked.txt\n")
        config = self.work / "global.gitconfig"
        config.write_text(f"[core]\n    excludesFile = {ignore}\n")
        env = dict(self.env, GIT_CONFIG_GLOBAL=str(config))
        self.assertEqual(publish.candidate(self.cfg, self.work, TARGET, DONE, env), ("demo", self.oid))
        (self.repo / "untracked.txt").write_text("uncommitted work")
        with self.assertRaises(publish.PublishError):
            publish.candidate(self.cfg, self.work, TARGET, DONE, env)

    def test_block_dirty_wrong_branch_changed_oid_and_failed_review(self):
        tid = self.clone()
        def candidate(target=TARGET):
            return publish.candidate(self.cfg, self.work, target, DONE, self.env)
        first = candidate()
        for bad in ("alice/demo@other", "alice/other@main"):
            with self.assertRaises(ValueError):
                candidate(bad)
        (self.repo / "file").write_text("second")
        with self.assertRaises(ValueError):
            candidate()
        self.git(self.repo, "commit", "-qam", "changed")
        with self.assertRaises(ValueError):
            publish.freeze(self.cfg, self.work, TARGET, DONE, self.env, first)
        with patch.object(publish, "send") as send:
            self.night(4, worker=Fake(DONE), manager=Fake("FAIL\nunsafe")).run(max_tasks=1)
            send.assert_not_called()
            self.assertIsNone(db.get(self.conn, tid)["publish_oid"])

    def test_push_only_retry_publishes_only_reviewed_oid(self):
        tid = self.clone()
        manager, worker = Fake("PASS\nchecked"), Fake(DONE)
        with patch.object(github_app, "token", side_effect=github_app.AppError("install first")):
            self.night(4, worker=worker, manager=manager).run(max_tasks=1)
        t = db.get(self.conn, tid)
        self.assertEqual(t["publish_state"], "failed", t["last_error"])
        self.assertIn(self.oid, manager.calls[0][0])
        self.assertIsNone(t["push_target"])
        self.assertIn("Retry push only", pages.task(t, None, app=True))
        self.assertNotIn("Retry push only", pages.task(t, None, app=True, lan=True))
        (self.repo / "file").write_text("changed after review")
        self.git(self.repo, "commit", "-qam", "new version")
        with self.assertRaises(ValueError):
            db.retry_publish(self.conn, tid, TARGET, "0"*40)
        web.act(self.cfg, self.conn, tid, {"action":"publish", "oid":self.oid, "target":TARGET})
        with self.assertRaises(ValueError):
            db.retry_publish(self.conn, tid, TARGET, self.oid)
        remote = Path(self.tmp) / "remote"
        self.git(self.tmp, "init", "-q", "--bare", str(remote))
        with patch.object(push, "DEST", str(remote)), patch.object(github_app, "token", return_value=None):
            self.night(4, worker=worker, manager=manager).process(db.get(self.conn, tid))
        self.assertEqual(self.git(remote, "rev-parse", "refs/heads/main"), self.oid)
        self.assertEqual(len(worker.calls), 1)
        self.assertEqual(len(manager.calls), 1)
        final = db.get(self.conn, tid)
        self.assertEqual((final["status"], final["publish_state"]), ("done", "verified"))
        self.assertFalse((publish.store() / t["publish_stage"]).exists())
        self.assertIn("Pushed and verified", Path(final["result_path"]).read_text())

    def serve(self, lan=False):
        self.cfg["paths"]["db"] = self.tmp + "/test.db"
        if lan:
            self.cfg["web"].update(view_lan_subnet="192.168.1.0/24", view_lan_control=True)
            handler = web.make_view_handler(self.cfg, "view")
            direct = patch.object(web, "_direct_lan", return_value=True)
            direct.start()
            self.addCleanup(direct.stop)
        else:
            handler = web.make_handler(self.cfg, "control")
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.address = server.server_address

    def request(self, path, data=None, cookie=""):
        c = http.client.HTTPConnection(*self.address, timeout=4)
        try:
            headers = {"Content-Type": "application/json", "Cookie": cookie,
                       "Origin": "http://%s:%d" % self.address}
            c.request("GET" if data is None else "POST", path,
                      None if data is None else json.dumps(data), headers)
            r = c.getresponse()
            if r.getheader("Content-Type", "").startswith("text/html"):
                if path.startswith("/github/created"):
                    self.assertEqual(r.getheader("Referrer-Policy"), "no-referrer")
                else:
                    self.assertNotEqual(r.getheader("Referrer-Policy"), "no-referrer")
            return r.status, r.read().decode(), r.getheader("Set-Cookie", "").split(";")[0]
        finally:
            c.close()

    def test_setup_requires_login_and_single_use_browser_state(self):
        self.serve()
        self.assertNotIn("name=manifest", self.request("/github")[1])
        self.assertEqual(self.request("/github/suggest", {})[0], 403)
        status, _, session = self.request("/login", {"token":"control", "next":"/github"})
        self.assertEqual(status, 303)
        _, form, temporary = self.request("/github", cookie=session)
        self.assertIn("name=manifest", form)
        manifest = github_app.manifest(self.cfg)
        self.assertFalse(manifest["public"])
        self.assertEqual(manifest["redirect_url"], "https://studio.example.org/github/created")
        self.assertEqual(manifest["default_permissions"], github_app.PERMISSIONS)
        state = re.search(r"new\?state=([\w-]+)", form)[1]
        callback = f"/github/created?state={state}&code=registration"
        with patch.object(github_app, "api", return_value=APP) as api:
            self.assertEqual(self.request(callback, cookie=session)[0], 403)
            self.assertEqual(self.request(callback+"-fake", cookie="bad")[0], 403)
            status, result, _ = self.request(callback, cookie=temporary)
            self.assertEqual(status, 200)
            self.assertIn("/apps/night-elves-alice/installations/new", result)
            self.assertNotIn("PRIVATE KEY", result)
            self.assertEqual(self.request(callback, cookie=temporary)[0], 403)
            api.assert_called_once_with("/app-manifests/registration/conversions", body={})
        with patch.object(github_app, "installation", return_value=("", {"id":6, "repository_selection":"all"})):
            self.assertIn("Connected", self.request("/github", cookie=session)[1])
        self.assertEqual(self.request("/tasks", {"tier":"agent","prompt":"x","push_target":"eve/demo@main"}, session)[0], 400)
        self.assertEqual(self.request("/tasks", {"tier":"agent","prompt":"x","push_target":TARGET}, session)[0], 201)

    def test_lan_cannot_approve_retry_or_edit_an_approved_task(self):
        self.serve(lan=True)
        self.assertEqual(self.request("/github")[0], 404)
        self.assertNotIn("name=push_target", self.request("/")[1])
        self.assertEqual(self.request("/tasks", {"tier":"agent","prompt":"x","push_target":TARGET})[0], 403)
        self.assertEqual(self.request("/tasks", {"tier":"agent","prompt":"x"})[0], 201)
        self.assertEqual(self.request("/tasks/1", {"push_target":TARGET})[0], 403)
        self.assertEqual(self.request("/tasks/1", {"action":"publish"})[0], 403)
        self.assertEqual(self.request("/tasks/1", {"prompt":"allowed"})[0], 200)
        with db.connect(self.cfg["paths"]["db"]) as conn:
            db.change(conn, 1, push_target=TARGET)
            self.assertEqual(self.request("/tasks/1", {"prompt":"changed"})[0], 403)
            self.assertEqual(self.request("/tasks/1", {"action":"now"})[0], 403)
            self.assertEqual(db.get(conn, 1)["prompt"], "allowed")
            self.assertEqual(db.get(conn, 1)["push_target"], TARGET)

    def test_failed_task_can_be_authorized_and_requeued_atomically(self):
        tid = db.add_task(self.conn, "build", tier="agent")
        db.update(self.conn, tid, status="failed", attempts=2, last_error="No push authorized.")
        web.act(self.cfg, self.conn, tid, {"queue_push":"1", "push_target":TARGET})
        t = db.get(self.conn, tid)
        self.assertEqual((t["status"], t["attempts"], t["push_target"]), ("queued", 0, TARGET))
        self.assertFalse(t["last_error"])
        with self.assertRaises(ValueError):
            web.act(self.cfg, self.conn, tid, {"queue_push":"1", "push_target":TARGET})

    def test_saved_commit_must_match_github_and_new_work_clears_receipt(self):
        tid = self.clone()
        def send(repo, *args, token=None):
            if args[0] == "ls-remote":
                return subprocess.CompletedProcess([], 0, "0"*40 + "\trefs/heads/main\n")
            if args[0] == "push":
                self.assertEqual(args[-1], self.oid + ":refs/heads/main")
                self.assertEqual(token, "sensitive")
                return subprocess.CompletedProcess([], 0, "OK")
            return git(repo, *args)
        git = publish._git
        with patch.object(publish, "_git", side_effect=send), patch.object(github_app, "token", return_value="sensitive"):
            self.night(4, worker=Fake(DONE), manager=Fake("PASS")).run(max_tasks=1)
        t = db.get(self.conn, tid)
        self.assertEqual(t["publish_state"], "failed")
        self.assertIn("Could not verify", t["last_error"])
        self.assertNotIn("sensitive", Path(t["result_path"]).read_text())
        db.update(self.conn, tid, status="running", publish_state="sending")
        db.requeue_stale(self.conn)
        self.assertEqual(db.get(self.conn, tid)["publish_state"], "failed")
        db.requeue(self.conn, tid)
        self.assertFalse((publish.store() / t["publish_stage"]).exists())
        with self.assertRaises(ValueError):
            db.retry_publish(self.conn, tid, TARGET, self.oid)

    def test_github_header_only_for_github_and_no_user_config_or_argv_token(self):
        with patch("subprocess.run") as run:
            publish._git(self.tmp, "push", "https://github.com/alice/demo.git", token="sensitive")
        self.assertNotIn("sensitive", str(run.call_args.args))
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertIn("--config-env=http.https://github.com/.extraHeader=ELVES_HTTP_AUTH", run.call_args.args[0])
        self.assertNotIn("GH_TOKEN", env)

    def test_no_personal_fallback_or_force_push_over_new_history(self):
        self.clone()
        with self.assertRaises(ValueError):
            push.run(self.cfg, self.work, TARGET, DONE, self.env)
        first = publish.candidate(self.cfg, self.work, TARGET, DONE, self.env)
        stage = publish.freeze(self.cfg, self.work, TARGET, DONE, self.env, first)
        (self.repo / "file").write_text("newer")
        self.git(self.repo, "commit", "-qam", "newer work")
        remote = Path(self.tmp) / "remote"
        self.git(self.tmp, "clone", "-q", "--bare", str(self.repo), str(remote))
        with patch.object(push, "DEST", str(remote)), patch.object(github_app, "token", return_value=None):
            with self.assertRaisesRegex(publish.PublishError, "rejected"):
                publish.send(self.cfg, TARGET, self.oid, stage)
        self.assertEqual(self.git(remote, "rev-parse", "main"), self.git(self.repo, "rev-parse", "main"))

    def test_hosted_executor_requires_a_separate_workspace_reviewer(self):
        tid = self.clone()
        self.cfg["roles"].update(agent="worker", local_agent="", agent_review=["worker","claude_api"])
        manager, worker = Fake("PASS"), Fake(DONE)
        with patch.object(publish, "send") as send:
            self.night(4, worker=worker, manager=manager).run(max_tasks=1)
            send.assert_not_called()
            self.assertEqual(db.get(self.conn, tid)["pending_review"], DONE)
            self.cfg["roles"].update(agent_review="manager")
            send.return_value = "Verified"
            self.night(5, worker=worker, manager=manager).run(max_tasks=1)
            send.assert_called_once()
            self.assertEqual(len(worker.calls), 1)
            self.assertEqual(len(manager.calls), 1)

    def enable_services(self):
        self.cfg["push"].update(prompt_targets=True, lan_prompt_targets=True)
        self.cfg["services"] = {"demo": dict(target=TARGET, entries=["server.js"], data_env="DEMO_DATA_DIR",
                                              checks=["http://127.0.0.1:8787/"], expect=["ready"])}

    def test_prompt_must_contain_direct_owned_instruction(self):
        self.enable_services()
        for text in ("Read https://github.com/alice/demo", "Don't push to alice/demo",
                     "How do I push to alice/demo?", "Push to alice/demo or alice/other",
                     "Push to eve/demo", "Never push to alice/demo", "Example: push to alice/demo",
                     "Push to https://github.com/alice/demo/issues/1", "Push to alice/demo on branch test",
                     "Push to alice/demo and push to alice/other", "Read alice/other. Push to alice/demo",
                     "Push to alice/demo.evil.com/path", "Run a dry run and push to alice/demo",
                     "Push to alice/demo on feature/new", "Push to alice/demo if I approve"):
            with self.subTest(text=text):
                self.assertIsNone(publish.instruction(self.cfg, text))
        with patch.object(publish, "suggest", return_value="alice/demo@stable") as suggest:
            fields = {}
            publish.intake(self.cfg, "Fix it and push to alice/demo.", fields)
            self.assertEqual(fields["push_target"], "alice/demo@stable")
            publish.intake(self.cfg, "Push to alice/demo@feature/v2", fields := {})
            self.assertEqual(fields["push_target"], "alice/demo@feature/v2")
            self.assertIsNone(fields["studio_service"])
            self.assertEqual(suggest.call_count, 2)

    def test_lan_auto_to_approved_immediate_agent_and_service(self):
        self.enable_services()
        self.serve(lan=True)
        self.assertIn("name=push_target", self.request("/")[1])
        prompt = ("Build a dashboard. Push everything with a readme to https://github.com/alice/demo.git "
                  "and start the app running on the Mac Studio when done")
        with patch.object(publish, "suggest", return_value=TARGET):
            code, data, _ = self.request("/tasks", dict(prompt=prompt, tier="auto", override_hours=True))
        self.assertEqual(code, 201, data)
        with db.connect(self.cfg["paths"]["db"]) as conn:
            task = db.get(conn, json.loads(data)["id"])
            self.assertEqual((task["tier"], task["push_target"], task["studio_service"], task["override_hours"]),
                             ("agent", TARGET, "demo", 1))
            self.assertIn("Run now requested", self.request("/t/1")[1])
            self.assertEqual(self.request("/tasks/1", {"action": "now"})[0], 200)
            self.assertEqual(self.request("/tasks/1", {"action": "override_hours"})[0], 200)
            db.change(conn, 1, prompt="new instructions")
            self.assertIsNone(db.get(conn, 1)["studio_service"])
            self.assertEqual(db.get(conn, 1)["push_target"], TARGET)
        self.assertEqual(self.request("/tasks", dict(prompt="hello", push_target="eve/demo@main"))[0], 400)

    def test_preview_follows_intent_and_submission_checks_for_changed_destination(self):
        self.enable_services()
        self.serve(lan=True)
        def preview(prompt, status=200):
            code, data, _ = self.request("/github/suggest", dict(prompt=prompt, automatic=True))
            self.assertEqual(code, status, data)
            return json.loads(data).get("target")
        with patch.object(publish, "suggest", return_value="alice/demo@stable") as suggest:
            self.assertEqual(preview("! agent: Push to alice/demo@feature/v2."), "alice/demo@feature/v2")
            for prompt in ("Read alice/demo", "Don't push to alice/demo", "Example: push to alice/demo"):
                self.assertIsNone(preview(prompt))
            preview("Push to alice/demo or alice/other", 400)
            suggest.assert_not_called()
            self.assertEqual(preview("Push to alice/demo"), "alice/demo@stable")
            suggest.assert_called_once()
            code, data, _ = self.request("/tasks", dict(prompt="Push to alice/demo", push_preview=TARGET))
            self.assertEqual(code, 400)
            self.assertIn("destination changed", data)
            with db.connect(self.cfg["paths"]["db"]) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_schedule_modes_and_legacy_phone_shorthand(self):
        self.serve(lan=True)
        self.assertEqual(self.request("/tasks", dict(prompt="test", schedule="at"))[0], 400)
        for payload, timed, immediate in [
            (dict(schedule="nightly", at="2pm"), False, False),
            (dict(schedule="at", at="2pm"), True, False),
            (dict(schedule="now", at="old time"), True, True),
            (dict(prompt="at 2pm test"), True, False),
            (dict(override_hours="1"), True, True),
        ]:
            code, data, _ = self.request("/tasks", {"prompt":"test", **payload})
            self.assertEqual(code, 201, data)
            with db.connect(self.cfg["paths"]["db"]) as conn:
                task = db.get(conn, json.loads(data)["id"])
                self.assertEqual((bool(task["run_after"]), bool(task["override_hours"])), (timed, immediate))

    def test_push_form_distinguishes_new_task_from_edit_and_run_now(self):
        self.enable_services()
        self.serve(lan=True)
        home = self.request("/")[1]
        self.assertIn("Keep local", home)
        self.assertNotIn("Leave blank to keep changes local", home)
        with patch.object(publish, "suggest") as suggest, patch.object(github_app, "installation"):
            code, _, _ = self.request("/tasks", dict(prompt="Push to alice/demo@dev.", push_target=TARGET))
            self.assertEqual(code, 201)
            suggest.assert_not_called()
        edit = self.request("/t/1")[1]
        self.assertIn(f'push_target value="{TARGET}"', edit)
        self.assertIn("retries keep this destination", edit)
        with db.connect(self.cfg["paths"]["db"]) as conn:
            self.assertEqual(self.request("/tasks/1", dict(action="now"))[0], 200)
            self.assertEqual(db.get(conn, 1)["push_target"], TARGET)
            with patch.object(github_app, "installation"):
                self.assertEqual(self.request("/tasks/1", dict(action="save", push_target=""))[0], 200)
                self.assertEqual(db.get(conn, 1)["push_target"], TARGET)
            self.assertEqual(self.request("/tasks/1", dict(action="save", keep_local=True))[0], 200)
            self.assertIsNone(db.get(conn, 1)["push_target"])
            self.assertEqual(db.get(conn, 1)["push_mode"], "local")
            self.assertIn("name=push_options", self.request("/t/1")[1])
            with patch.object(publish, "suggest", return_value=TARGET):
                self.assertEqual(self.request("/tasks/1", dict(action="save", push_options="1", push_target=""))[0], 200)
            self.assertEqual(db.get(conn, 1)["push_target"], "alice/demo@dev")

    def test_real_soak_phrasings_and_repository_context(self):
        self.enable_services()
        for prompt in (
            "Build a CLI. Push it to alice/demo.",
            "Build a CLI and push to https://github.com/alice/demo",
            "Push everything with a readme to https://github.com/alice/demo.git and start the app running on the mac studio when done",
            "Build a CLI. Push the result to https://github.com/alice/demo when done.",
            "Build a CLI. Push to alice/demo once the tests pass.",
            "Build a CLI. Push to alice/demo if the tests pass.",
            "Do not touch other repos. Push to alice/demo.",
            "Build a CLI with no dependencies. Push to alice/demo.",
            "Fix the bug in https://github.com/alice/demo and push to alice/demo.",
            "Why is the build slow? Fix it and push to alice/demo.",
            "Build a CLI. Commit and push to alice/demo.",
            "Build a CLI. Push to alice/demo, then report.",
            "Build a CLI. Push it to my repo alice/demo.",
            "Build a CLI, run `npm test`, then push to alice/demo.",
            "Can you push to alice/demo?",
            "Push to `alice/demo`.",
            "Push to demo.", "Update alice/demo without breaking it, then push.",
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(publish.instruction(self.cfg, prompt), ("demo", None))
        self.assertEqual(publish.instruction(self.cfg, "Update alice/demo. Push to main."), ("demo", "main"))
        for prompt in ('Do not push to alice/demo.', 'Explain how to push to alice/demo.',
                       'The example is "Push to alice/demo".', 'Implement push notifications in alice/demo.',
                       'Read alice/demo. Do not push.', 'Read the commands: `push to alice/demo`'):
            self.assertFalse(publish.requested(self.cfg, prompt))

    def test_missing_or_ambiguous_target_stops_before_queue_or_model(self):
        self.enable_services()
        self.serve(lan=True)
        for text in ("Push to GitHub.", "Push to main", "Build it, then push.", "Push to alice/a or alice/b.",
                     "Exercise immediate Auto and Agent runs, explicit pushes to my alice repositories.",
                     "Push to eve/demo"):
            self.assertEqual(self.request("/tasks", {"prompt": text})[0], 400, text)
        with patch.object(github_app, "installation", side_effect=github_app.AppError("no access")):
            self.assertEqual(self.request("/tasks", {"prompt": "Build", "push_target": TARGET})[0], 400)
        with db.connect(self.cfg["paths"]["db"]) as conn:
            self.assertFalse(db.list_tasks(conn))
        tid = db.add_task(self.conn, "Fix and push to main", tier="agent")
        self.night(4).run(max_tasks=1)
        self.assertIn("without a destination", db.get(self.conn, tid)["last_error"])
        self.assertFalse(self.conn.execute("SELECT 1 FROM spend").fetchall())

    def test_standing_target_survives_edit_retry_and_publication_until_removed(self):
        self.enable_services()
        target = "alice/demo@feature/test"
        tid = db.add_task(self.conn, "Build", tier="agent", push_target=target)
        edit = lambda **fields: web.act(self.cfg, self.conn, tid, fields)
        with patch.object(github_app, "installation"):
            edit(prompt="Build the application", push_target="")
            db.update(self.conn, tid, status="failed", pending_review="untrusted old review")
            edit(action="retry")
            t = db.get(self.conn, tid)
            self.assertEqual((t["push_target"], t["push_mode"], t["pending_review"]), (target, "standing", None))
            with self.assertRaisesRegex(ValueError, "conflicts"):
                edit(prompt="Push to alice/other")
            db.update(self.conn, tid, status="done", push_target=None, publish_target=target,
                      publish_oid="f"*40, publish_state="verified")
            edit(action="retry")
            self.assertEqual(db.get(self.conn, tid)["push_target"], target)
            self.assertIsNone(db.get(self.conn, tid)["publish_state"])
            edit(action="resubmit", extra="Cover edge cases")
            self.assertEqual(db.get(self.conn, tid)["push_target"], target)
            edit(keep_local=True)
            db.cancel(self.conn, tid)
            edit(action="retry")
            self.assertIsNone(db.get(self.conn, tid)["push_target"])

    def test_immediate_retry_from_failed_task(self):
        self.enable_services()
        tid = db.add_task(self.conn, "Build. Push to alice/demo and start it on the Studio.")
        db.update(self.conn, tid, status="failed", attempts=2)
        with patch.object(publish, "suggest", return_value=TARGET):
            web.act(self.cfg, self.conn, tid, dict(queue_push="now"))
        t = db.get(self.conn, tid)
        self.assertEqual((t["push_target"], t["studio_service"], t["status"], t["override_hours"]),
                         (TARGET, "demo", "queued", 1))
        self.assertTrue(t["run_after"])

    def test_service_retry_checks_remote_and_never_repeats_push(self):
        from elves import studio
        tid = self.clone()
        self.enable_services()
        self.cfg["push"]["prompt_targets"] = False
        db.update(self.conn, tid, studio_service="demo", prompt="Start it on the Studio")
        manager, worker = Fake("PASS\nchecked"), Fake(DONE)
        with patch.object(publish, "send", return_value="Verified") as send, \
             patch.object(studio, "install", side_effect=[studio.ServiceError("offline"), "running"]) as install, \
             patch.object(publish, "confirm_head") as head:
            self.night(4, worker=worker, manager=manager).run(max_tasks=1)
            t = db.get(self.conn, tid)
            self.assertEqual(t["publish_state"], "service_failed", t["last_error"])
            self.assertIn("Retry Studio service", pages.task(t, None, app=True))
            web.act(self.cfg, self.conn, tid, dict(action="publish", oid=self.oid, target=TARGET))
            self.assertEqual(db.get(self.conn, tid)["publish_state"], "service_retry")
            self.night(5, worker=worker, manager=manager).process(db.get(self.conn, tid))
            self.assertEqual(db.get(self.conn, tid)["status"], "done")
            self.assertEqual(install.call_count, 2)
            self.assertEqual(len(worker.calls), 1)
            head.assert_called_once()
            send.assert_called_once()
