"""Exercise the actual host Git path against an isolated bare remote."""
import copy, hashlib, json, subprocess, tempfile, unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from elves import config, db, live, publish, releases, repairs, soak
from elves.dispatcher import Night


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.remote = root / "remote.git"
        self.cfg = cfg = copy.deepcopy(config.DEFAULTS)
        cfg["paths"].update(db=str(root / "queue.db"), results=str(root / "results"), work=str(root / "work"))
        (root / "results").mkdir()
        cfg["jobs"].update(panzer_war=True, panzer_repair=True, panzer_publish=True)
        cfg["github"]["owner"] = "jsherman999"
        cfg["push"].update(owners=["jsherman999"], github_app=True)
        self.conn = db.connect(cfg["paths"]["db"])
        self.addCleanup(self.conn.close)
        self.now = lambda: datetime(2026, 12, 19, 2).astimezone()
        soak.schedule(self.conn, cfg, self.now())
        db.update(self.conn, 1, status="failed")
        self.tid = db.add_task(self.conn, "fix", tier="agent", source=db.REPAIR, parent_id=1)
        self.work = root / "work" / str(self.tid)
        self.name = "packages/pl/src/engine.ts"
        base = root / "base"
        for folder in [self.work, base]:
            (folder / self.name).parent.mkdir(parents=True)
        (base / self.name).write_text("before\n")
        self.git(base, "init", "-q", "-b", "main")
        self.git(base, "add", ".")
        self.git(base, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "base")
        self.git(root, "clone", "-q", "--bare", str(base), str(self.remote))
        (base / ".git").rename(root / "test.git")
        self.sha = self.git(self.remote, "rev-parse", "main")
        self.test = repairs.regression(self.sha, "bug")
        self.conn.execute("INSERT INTO soak_repairs VALUES(?,?,?,?,?)",
                          (self.tid, self.sha, "bug", "2026-12-19", '[["s07",71632]]'))
        self.conn.commit()
        self.row = repairs.record(self.conn, self.tid)
        (self.work / self.name).write_text("after\n")
        (self.work / self.test).write_text("regression\n")
        edits, diff = repairs._changes(base, self.work, self.test)
        (self.work / repairs.PATCH).write_text(diff)
        self.proof = dict(revision=self.sha, edits=edits, digest=hashlib.sha256(diff.encode()).hexdigest(),
                          games=[("s07", 71632, "german")])
        self.enterContext(patch.object(releases, "URL", str(self.remote)))
        self.enterContext(patch.object(publish, "store", return_value=root / "private"))
        self.token = self.enterContext(patch("elves.github_app.token", return_value="fake"))
        git = publish._git
        self.transport = self.enterContext(patch.object(publish, "_git", side_effect=lambda repo, *a, **kw: git(repo, *a)))
        self.stage = Mock()

    @staticmethod
    def git(folder, *args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args],
                                       cwd=folder, text=True).strip()

    def task(self):
        return db.get(self.conn, self.tid)

    def release(self):
        return releases.get(self.conn, self.tid)

    def start(self, reviewer="reviewer"):
        return releases.start(self.cfg, self.conn, self.task(), self.work, self.proof, "writer",
                              reviewer, self.now, self.stage)

    def advance(self):
        return releases.advance(self.cfg, self.conn, self.tid, self.now, self.stage)

    def test_publish_reviewed_bytes_and_resume_verification_without_agent_or_second_push(self):
        (self.work / self.name).write_text("changed after testing")
        (self.work / "token").write_text("unrelated")
        self.assertEqual(self.start(), "retried")
        self.token.assert_called_with(self.cfg, "panzer-war", contents_only=True)
        oid = self.release()["oid"]
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), oid)
        self.assertEqual(self.git(self.remote, "show", "main:" + self.name), "after")
        self.assertEqual(set(self.git(self.remote, "ls-tree", "-r", "--name-only", "main").splitlines()),
                         {self.test, self.name})
        self.assertEqual(self.task()["status"], "queued")
        self.assertEqual(live.stage(self.task(), self.release())["node"], "game_live")
        self.transport.reset_mock()
        night = Night(self.cfg, self.conn, {}, now_fn=self.now, log=lambda *_: None)
        with patch.object(releases, "verify_site", side_effect=[publish.PublishError("pending"), "phone + desktop"]) as verify:
            self.assertEqual(night.process(self.task()), "retried")
            self.assertEqual(self.release()["state"], "published")
            self.assertEqual(night.process(self.task()), "done")
            verify.assert_called_with(self.cfg, oid, [["s07", 71632, "german"]])
        self.transport.assert_not_called()
        self.assertEqual(self.release()["state"], "verified")
        self.assertIn("phone + desktop", (self.root / "results" / f"{self.tid}.md").read_text())
        self.assertFalse((publish.store() / self.release()["stage"]).exists())

    def test_lost_push_acknowledgement_reconciles_remote_without_pushing_twice(self):
        send = releases.send
        def lost(*args):
            send(*args)
            raise OSError("lost")
        with patch.object(releases, "send", side_effect=lost):
            self.assertEqual(self.start(), "retried")
        self.assertEqual(self.release()["state"], "ready")
        self.assertEqual(self.advance(), "retried")
        self.assertEqual(self.release()["state"], "published")
        self.assertEqual(sum(c.args[1] == "push" for c in self.transport.call_args_list), 1)

    def test_moved_main_blocks_push(self):
        with patch.object(releases, "send", side_effect=OSError()):
            self.start()
        self.git(self.remote, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                 "tag", "old", "main")
        new = self.git(self.remote, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                       "commit-tree", "main^{tree}", "-p", "main", "-m", "other")
        self.git(self.remote, "update-ref", "refs/heads/main", new)
        self.assertEqual(self.advance(), "failed")
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), new)
        self.assertIn("main moved", self.task()["last_error"])

    def test_only_independent_approved_repairs_eligible(self):
        self.assertEqual(self.start("writer"), "failed")
        self.cfg["jobs"]["panzer_publish"] = False
        self.assertEqual(self.start(), "failed")
        self.token.assert_not_called()

    def test_reject_changed_patch_and_mismatched_evidence(self):
        self.proof["games"][0] = ("s07", 1, "german")
        self.assertEqual(self.start(), "failed")
        self.proof["games"][0] = ("s07", 71632, "german")
        (self.work / repairs.PATCH).write_text("changed")
        self.assertEqual(self.start(), "failed")
        self.token.assert_not_called()

    def test_mismatched_tested_and_reviewed_trees_cannot_ship(self):
        self.proof["edits"][self.name] = "different\n"
        self.assertEqual(self.start(), "failed")
        self.assertIsNone(self.release())
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), self.sha)

    def test_persistent_live_failure_is_reported_as_already_pushed(self):
        self.start()
        with patch.object(releases, "verify_site", side_effect=publish.PublishError("live error")):
            for i in range(releases.RETRIES):
                result = self.advance()
        self.assertEqual(result, "failed")
        self.assertIn("Already pushed", self.task()["last_error"])
        self.assertEqual(self.release()["state"], "published")

    def test_probe_requires_exact_receipt_and_runs_with_clean_environment(self):
        game = ["s07", 71632, "german"]
        with patch("elves.releases.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps(dict(revision="old", games=[game, game]))
            with self.assertRaises(publish.PublishError):
                releases.verify_site(self.cfg, self.sha, [game])
            run.return_value.stdout = json.dumps(dict(revision=self.sha, games=[game, game]))
            self.assertIn("Desktop", releases.verify_site(self.cfg, self.sha, [game]))
            self.assertEqual(set(run.call_args.kwargs["env"]), {"PATH", "HOME", "TMPDIR"})
