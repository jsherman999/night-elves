"""Disposable credentials, workers and queues only."""
import contextlib
import io
import json
import os
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from test_elves import Base, Fake
from elves import auth, backends, db, notify, verify
from elves.backends import LoginRequired, Result

TOKEN = "sk-ant-oat01-" + "sample" * 5
DONE = "STATUS: DONE\nCHECK: test -d ."

def expired(*args):
    raise LoginRequired("Claude login required", Result(""))

class AuthTests(Base):
    def setUp(self):
        super().setUp()
        self.c = self.cfg["backends"]["claude_cli"]
        self.c.update(argv=["claude","-p"], use_setup_token=True)
        self.path = Path(self.tmp)/"private"/"claude.oauth"
        p = patch.object(auth, "token_path", return_value=self.path)
        p.start()
        self.addCleanup(p.stop)

    def test_only_claude_gets_setup_token(self):
        with patch.dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN="other",
                        CLAUDE_CODE_OAUTH_REFRESH_TOKEN="other", ANTHROPIC_AUTH_TOKEN="no",
                        ANTHROPIC_API_KEY="no"):
            check = backends.environ(self.c, self.tmp)
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", auth.claude_env(self.c, check))
            auth.install(TOKEN)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            env = auth.claude_env(self.c, check)
            self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], TOKEN)
            self.assertEqual(env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"], "1")
            for key in ("ANTHROPIC_AUTH_TOKEN","ANTHROPIC_API_KEY","CLAUDE_CODE_OAUTH_REFRESH_TOKEN"):
                self.assertNotIn(key, env)
            for settings in (self.c, {}, {"env_unset":[]}, {"argv":["opencode"]}):
                env = backends.environ(settings, self.tmp)
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
                self.assertNotIn("CLAUDE_CODE_OAUTH_REFRESH_TOKEN", env)
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", check)
            with self.assertRaises(ValueError):
                auth.claude_env(dict(self.c, argv=["bash"]), check)
            self.assertIn(str(Path.home()/".config"), verify.secrets(self.cfg))

    def test_bad_token_file_is_never_read(self):
        auth.install(TOKEN)
        self.path.chmod(0o644)
        with self.assertRaises(LoginRequired) as cm:
            backends.Command("claude",self.c).run("test")
        self.assertNotIn(TOKEN, str(cm.exception))
        self.path.unlink()
        self.path.symlink_to("/dev/null")
        with self.assertRaises(OSError):
            auth.read_token()

    def test_failed_probe_leaves_old_credential_and_no_token_in_logs(self):
        auth.install(TOKEN)
        new = TOKEN + "new"
        logs = io.StringIO()
        with patch("sys.stdin", io.StringIO(new)), patch.object(auth, "_run",
                return_value=subprocess.CompletedProcess([],1,new,new)) as probe, \
                contextlib.redirect_stderr(logs), contextlib.redirect_stdout(logs):
            self.assertEqual(auth.setup(self.cfg),1)
        self.assertNotIn(new, str(probe.call_args.args[0]))
        self.assertNotIn(TOKEN, logs.getvalue())
        self.assertEqual(auth.read_token(), TOKEN)

    def test_renewal_and_host_check_never_echo_credentials(self):
        self.cfg["github"].update(owner="owner",check_host_login=True)
        now = datetime(2026,12,30,tzinfo=timezone.utc)
        status = json.dumps(dict(loggedIn=True,loginExpiresAt="2027-01-07T12:00:00Z",extra=TOKEN))
        with patch.object(auth, "_run",side_effect=[
                subprocess.CompletedProcess([],0,status,""),
                subprocess.CompletedProcess([],0,"other-login",TOKEN)]):
            results = list(auth.checks(self.cfg, now))
        self.assertEqual([r[0] for r in results], [True,True])
        self.assertNotIn("other-login", str(results))
        self.assertNotIn(TOKEN, str(results))

    def test_install_only_after_subscriber_probe(self):
        with patch("sys.stdin", io.StringIO(TOKEN)), patch.object(auth, "_run",return_value=
                subprocess.CompletedProcess([],0,'{"usage":{"output_tokens":1}}',"")) as probe, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(auth.setup(self.cfg), 0)
        self.assertIn("--restricted", probe.call_args.args[0])
        self.assertNotIn("ANTHROPIC_API_KEY",probe.call_args.args[1])
        self.assertEqual(auth.read_token(), TOKEN)
        with patch.object(auth, "_run") as probe:
            checks = list(auth.checks(self.cfg))
            probe.assert_not_called()
        self.assertFalse(checks[0][0])
        self.assertNotIn(TOKEN,str(checks))

class RecoveryTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["roles"].update(local_agent="local_worker",agent_review="reviewer",agent="cloud")
        self.cfg["limits"]["local_on_login_failure"]=True
        self.cfg["backends"].update(cloud=dict(type="command",window=[1,7],session_args=["-s","{session}"]),
                                     local_worker=dict(type="command"),reviewer=dict(type="command"))
        self.cloud, self.local, self.manager = Fake(expired), Fake(DONE), Fake("PASS")
        self.agents = dict(cloud=self.cloud, local_worker=self.local, reviewer=self.manager)

    def add(self, **kw):
        return db.add_task(self.conn, "audit the snapshot", tier="agent",priority=1,**kw)

    @patch.object(verify, "run_check",return_value=(0,""))
    def test_new_jobs_and_retries_keep_review_and_quota(self, check):
        one,two=self.add(),self.add()
        db.update(self.conn,one,attempts=1,timeouts=1)
        night=self.night(3,**self.agents)
        self.assertEqual(night.run()["done"],2)
        self.assertEqual(len(self.cloud.calls),1)
        self.assertEqual(check.call_count,2)
        self.assertEqual(len(self.manager.calls),2)
        self.assertEqual(db.runs_since(self.conn,"cloud",night.period_start),0)
        self.assertEqual(db.runs_since(self.conn,"local_worker",night.period_start),2)
        self.assertTrue(db.recovered_since(self.conn,one,night.period_start))
        self.assertEqual(db.get(self.conn,one)["attempts"],1)
        self.assertEqual(db.get(self.conn,two)["backend"],"local_worker")
        self.assertIn("Login failed for cloud", notify.digest(self.cfg, self.conn, night.run_start))
        self.assertNotIn("Claude login required", str(self.local.calls))

    def test_recovery_start_failure_is_bounded(self):
        tid = self.add()
        self.local.fail = 3
        self.night(3, **self.agents).run()
        self.night(3, **self.agents).run()
        self.assertEqual(len(self.local.calls), 1)
        self.assertEqual(db.get(self.conn, tid)["attempts"], 1)

    def test_no_recovery_for_push_or_last_attempt_and_no_lost_session(self):
        one,two,three=self.add(push_target="owner/repo@main"),self.add(),self.add()
        db.update(self.conn,one,session="local_worker previous")
        db.update(self.conn,two,attempts=2)
        db.update(self.conn,three,timeouts=3)
        self.night(3,**self.agents).run()
        self.assertFalse(self.local.calls)
        self.assertEqual(db.get(self.conn,one)["session"],"local_worker previous")
        self.assertEqual(db.get(self.conn,one)["push_target"],"owner/repo@main")
        for tid in (one,two,three):
            self.assertEqual(db.get(self.conn,tid)["status"],"queued")

    @patch.object(verify,"run_check",return_value=(0,""))
    def test_rejection_does_not_spin_or_bypass_window(self, check):
        tid=self.add()
        self.manager.reply="FAIL\nMissing rows"
        self.night(3,**self.agents).run()
        self.night(3,**self.agents).run()
        self.assertEqual(len(self.local.calls),1)
        self.assertEqual(len(self.cloud.calls),1)
        self.assertEqual(db.get(self.conn,tid)["attempts"],1)
        self.assertEqual(db.get(self.conn,tid)["status"],"queued")
        # A fresh timer can use Claude after the cooldown, but only one recovery per night.
        self.night(3,hour=3,**self.agents).run()
        self.assertEqual(len(self.cloud.calls),2)
        self.assertEqual(len(self.local.calls),1)
        self.assertEqual(db.get(self.conn,tid)["attempts"],1)
        db.record_spend(self.conn,"cloud",tid,"login",ts="2026-11-03T06:59:00Z")
        self.add()
        self.night(3,hour=7,**self.agents).run()
        self.assertEqual(len(self.local.calls),1)

    def test_no_manager_no_downgrade(self):
        self.add()
        self.cfg["roles"]["agent_review"]=""
        self.night(3,**self.agents).run()
        self.assertFalse(self.local.calls)
