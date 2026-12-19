"""Exercise host publishing with real Git and a local bare destination. No GitHub writes."""
import http.client
import json
import re
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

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
