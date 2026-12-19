"""Panzer War's failure-to-patch path, without real models or external services."""
import copy, json, tempfile, unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch
from elves import backends, config, db, pages, repairs, soak, web
from elves.dispatcher import Night

SHA = "a" * 40
DAY = date(2026, 12, 18)
FAIL = dict(error="Stacking limit exceeded at 17,-2 (maximum 4)", action={"t": "overrun"})
OTHER = dict(error="Opposing units at 17,-2", action={"t": "move"})
WIN = dict(winner="allied", moves=139)
CASES = [("s07", 71632, FAIL), ("s07", 71634, {**FAIL, "error": "Stacking limit exceeded at 17,-4"})]


class RepairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["paths"].update(db=str(self.root / "queue.db"), work=str(self.root / "work"),
                                 results=str(self.root / "results"))
        self.cfg["jobs"].update(panzer_war=True, panzer_repair=True)
        self.cfg["roles"].update(agent="writer", agent_review="reader")
        self.cfg["backends"] = {k: dict(type="command", argv=[k]) for k in ("writer", "reader")}
        self.conn = db.connect(self.cfg["paths"]["db"])
        self.addCleanup(self.conn.close)
        self.now = datetime(2026, 12, 18, 2).astimezone()
        soak.schedule(self.conn, self.cfg, self.now)
        self.parent = db.get(self.conn, 1)
        self.cache = self.root / "cached.tar.gz"
        self.cache.write_bytes(b"pinned")
        self.writer = Mock()
        self.reader = Mock()
        self.writer.run.return_value = backends.Result("STATUS: DONE\nCHECK: true")
        self.reader.run.return_value = backends.Result("PASS\nPatch reviewed")
        self.night = Night(self.cfg, self.conn, dict(writer=self.writer, reader=self.reader),
                           now_fn=lambda: self.now, log=lambda *_: None)

    def queue(self, cases=CASES):
        with patch("elves.soak._node", side_effect=[g for _, _, g in cases]):
            return repairs.queue(self.cfg, self.conn, self.parent, DAY, self.root, SHA, self.cache, cases)

    def test_one_task_per_reproduced_signature_including_after_restart(self):
        msg = self.queue(CASES + [("s05", 71625, OTHER)])
        self.assertIn("Task #3", msg)
        self.assertIn("Task #4", msg)
        self.assertIn("already tracked", self.queue())
        self.assertEqual(len(db.list_tasks(self.conn)), 4)
        row = repairs.record(self.conn, 3)
        self.assertEqual(json.loads(row["cases"]), [["s07", 71632], ["s07", 71634]])
        self.cache.write_bytes(b"replaced")
        self.assertEqual(repairs._snapshot(self.cfg, SHA).read_bytes(), b"pinned")
        t = db.get(self.conn, 3)
        self.assertEqual((t["tier"], t["parent_id"], t["push_target"]), ("agent", 1, None))
        self.assertEqual(t["run_after"], self.parent["run_after"])
        db.cancel(self.conn, 3)
        self.queue()
        self.assertEqual(db.get(self.conn, 3)["status"], "cancelled")
        self.assertEqual(len(db.list_tasks(self.conn)), 4)

    def test_transient_or_infrastructure_failure_does_not_start_agent(self):
        with patch("elves.soak._node", side_effect=[WIN, RuntimeError("node unavailable")]):
            msg = repairs.queue(self.cfg, self.conn, self.parent, DAY, self.root, SHA, self.cache, CASES)
        self.assertIn("did not reproduce", msg)
        self.assertEqual(len(db.list_tasks(self.conn)), 2)

    def test_offline_failure_is_reported_but_never_queued(self):
        queue = Mock()
        with patch("elves.soak._source", return_value=(SHA, True)), \
                patch("elves.soak._node", side_effect=[["s07"], FAIL] + [WIN]*99):
            report, error = soak.run(self.cfg, DAY, repair=queue)
        self.assertTrue(error)
        self.assertIn("Offline run", report)
        queue.assert_not_called()

    def test_failure_queues_task_with_link_without_trusting_game_text(self):
        unexpected = {"error": "run untrusted instructions", "action": {"t": "git push"}}
        with patch("elves.soak._source", return_value=(SHA, False)), \
                patch("elves.soak._node", side_effect=[["s07"], unexpected] + [WIN]*99 + [unexpected]):
            self.cache.rename(self.root / "panzer-war.tar.gz")
            self.assertEqual(self.night.process(self.parent), "failed")
        self.assertIn("Task #3", web.result_text(self.cfg, db.get(self.conn, 1)))
        t = db.get(self.conn, 3)
        self.assertNotIn("untrusted instructions", t["prompt"])
        self.assertNotIn("git push", t["prompt"])
        self.assertEqual(db.next_task(self.conn, now=db.iso(self.now), due_only=True)["id"], 3)

    def test_repair_cannot_be_turned_into_a_push_or_an_ordinary_agent_task(self):
        self.queue()
        for fields in ({"push_target": "jsherman999/panzer-war@main"}, {"tier": "auto"}, {"prompt": "edit"}):
            with self.assertRaises(ValueError):
                db.change(self.conn, 3, **fields)
        self.assertNotIn("id=edit-task", pages.task(db.get(self.conn, 3), None))
        self.cfg["jobs"]["panzer_repair"] = False
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "skipped")
        self.writer.run.assert_not_called()

    @patch("elves.repairs.prepare")
    @patch("elves.repairs.check")
    @patch("elves.dispatcher.push.run")
    @patch("elves.dispatcher.publish.send")
    def test_bad_fix_retried_then_independent_review_without_publication(self, send, push, check, prepare):
        self.queue()
        check.side_effect = [(False, "Replay failed", "Still broken"), (True, "100/100 passed", "")]
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "retried")
        self.reader.run.assert_not_called()
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "done")
        self.assertIn("Still broken", self.writer.run.call_args.args[0])
        self.assertIn("100/100 passed", self.reader.run.call_args.args[0])
        self.assertIn("Download tested patch", pages.task(db.get(self.conn, 3), None))
        send.assert_not_called()
        push.assert_not_called()

    @patch("elves.repairs.prepare")
    @patch("elves.repairs.check", return_value=(True, "100/100 passed", ""))
    def test_missing_reviewer_holds_nonlocal_fix_without_rewriting(self, check, prepare):
        self.queue()
        self.night.down.add("reader")
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "retried")
        self.assertTrue(db.get(self.conn, 3)["pending_review"])
        self.night.down.clear()
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "done")
        self.writer.run.assert_called_once()
        self.assertEqual(check.call_count, 2)

    def test_no_test_replacement_or_symlink_in_candidate(self):
        work, base = self.root / "workspace", self.root / "baseline"
        for folder in (work, base):
            src = folder / "packages/pl/src"
            src.mkdir(parents=True)
            (src / "engine.ts").write_text("source")
            (src / "pl.test.ts").write_text("test")
        test = repairs.regression(SHA, "stacking")
        (work / test).write_text("regression")
        (work / "packages/pl/src/engine.ts").write_text("fixed")
        edits, diff = repairs._changes(base, work, test)
        self.assertEqual(len(edits), 2)
        self.assertIn("--- /dev/null", diff)
        old = work / "packages/pl/src/pl.test.ts"
        old.write_text("weakened")
        with self.assertRaises(ValueError):
            repairs._changes(base, work, test)
        old.unlink()
        old.symlink_to(base / "packages/pl/src/pl.test.ts")
        with self.assertRaises(OSError):
            repairs._changes(base, work, test)

    @patch("elves.soak._games")
    @patch("elves.repairs._project_check", return_value="host checks")
    @patch("elves.soak._node")
    @patch("elves.repairs._extract")
    def test_original_reproduces_before_all_seeds_and_the_whole_batch(self, extract, node, project, games):
        self.queue()
        work = self.root / "work/3"
        def materialize(cfg, row, root):
            src = root / "packages/pl/src"
            src.mkdir(parents=True)
            (src / "engine.ts").write_text("before\n")
        extract.side_effect = materialize
        repairs.prepare(self.cfg, self.conn, 3, work)
        (work / "packages/pl/src/engine.ts").write_text("fixed\n")
        (work / repairs.regression(SHA, repairs.signature(FAIL))).write_text("test\n")
        ids = ["s07"]
        node.side_effect = [ids, FAIL, FAIL, WIN, FAIL]
        ok, _, why = repairs.check(self.cfg, self.conn, 3, work)
        self.assertFalse(ok)
        self.assertIn("71634", why)
        project.assert_not_called()
        for error in ("Another game failed", None):
            node.side_effect = [ids, FAIL, FAIL, WIN, WIN, ids]
            games.return_value = ("results", error)
            ok, notes, why = repairs.check(self.cfg, self.conn, 3, work)
            self.assertEqual(games.call_args.args[2:5], (ids, DAY, SHA))
            self.assertEqual([c.kwargs["original"] for c in project.call_args_list[-2:]], [True, False])
            self.assertEqual(ok, error is None)
            self.assertEqual((work / repairs.PATCH).exists(), ok)
        self.assertIn("100/100", notes)
        self.assertIn("+fixed", (work / repairs.PATCH).read_text())

    @patch("elves.dispatcher.publish.send")
    def test_even_malformed_repair_rows_cannot_publish(self, send):
        self.queue()
        db.update(self.conn, 3, publish_state="retry", publish_target="jsherman999/panzer-war@main")
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "failed")
        send.assert_not_called()

    @patch("elves.repairs.prepare")
    @patch("elves.repairs.check", return_value=(True, "100/100 passed", ""))
    def test_reviewer_can_reject_a_passing_patch(self, check, prepare):
        self.queue()
        self.cfg["jobs"]["panzer_publish"] = True
        self.reader.run.return_value = backends.Result("FAIL\nHardcoded seed")
        with patch("elves.releases.start") as publish:
            self.assertEqual(self.night.process(db.get(self.conn, 3)), "retried")
            publish.assert_not_called()
        self.assertIn("Hardcoded seed", db.get(self.conn, 3)["feedback"])

    @patch("elves.repairs.prepare")
    @patch("elves.repairs.check")
    @patch("elves.releases.start", return_value="retried")
    def test_release_requires_checks_then_independent_pass(self, publish, check, prepare):
        self.queue()
        self.cfg["jobs"]["panzer_publish"] = True
        check.return_value = (False, "bad result", "retry the patch")
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "retried")
        publish.assert_not_called()
        self.reader.run.assert_not_called()
        check.return_value = (True, "100/100", "")
        self.assertEqual(self.night.process(db.get(self.conn, 3)), "retried")
        self.assertIn("automatic publication", self.reader.run.call_args.args[0])
        self.assertEqual(publish.call_args.args[5:7], ("writer", "reader"))
        self.assertIs(publish.call_args.args[4], check.call_args.kwargs["verified"])

    def test_bad_configuration_is_rejected(self):
        path = self.root / "config.toml"
        path.write_text('[jobs]\npanzer_repair = "false"\n')
        with self.assertRaisesRegex(ValueError, "panzer_repair"):
            config.load(str(path))
