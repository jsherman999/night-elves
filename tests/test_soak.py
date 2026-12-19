"""Nightly games must stay isolated from model calls and the interactive queue."""
import copy, io, json, shutil, subprocess, tarfile, tempfile, unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import ANY, patch
from elves import config, db, pages, soak, web
from elves.dispatcher import Night


class SoakTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["paths"].update(db=str(self.root / "queue.db"), results=str(self.root / "results"),
                                 work=str(self.root / "work"))
        self.cfg["jobs"]["panzer_war"] = True
        self.conn = db.connect(self.cfg["paths"]["db"])
        self.addCleanup(self.conn.close)

    def tick(self, day=19, hour=1, due=True):
        now = datetime(2026, 12, day, hour).astimezone()
        return Night(self.cfg, self.conn, {}, now_fn=lambda: now, log=lambda *_: None).run(due_only=due)

    def test_opt_in_and_no_prompt_access(self):
        self.cfg["jobs"]["panzer_war"] = False
        self.tick()
        self.assertEqual(db.list_tasks(self.conn), [])
        with self.assertRaises(ValueError):
            db.add_task(self.conn, "run a job", tier="job")

    @patch("elves.soak.run", return_value=("100/100 passed", None))
    def test_once_per_night_across_both_workers(self, run):
        self.tick(hour=0)
        run.assert_not_called()
        queued, = db.list_tasks(self.conn)
        self.assertEqual(queued["run_after"], db.iso(datetime(2026, 12, 19, 1)))
        self.assertEqual(self.tick()["done"], 1)
        self.tick(due=False)
        run.assert_called_once_with(self.cfg, date(2026, 12, 19), progress=ANY)
        tomorrow, today = db.list_tasks(self.conn)
        self.assertEqual(tomorrow["status"], "queued")
        self.assertEqual(tomorrow["run_after"], db.iso(datetime(2026, 12, 20, 1)))
        self.assertEqual(today["status"], "done")
        self.assertIn("100/100 passed", Path(today["result_path"]).read_text())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM spend").fetchone()[0], 0)
        self.assertEqual(self.tick(20, due=False)["done"], 1)
        self.tick(20)
        self.assertEqual(run.call_count, 2)

    @patch("elves.soak.run", return_value=("report", None))
    def test_skip_only_one_night(self, run):
        self.tick(hour=0)
        task, = db.list_tasks(self.conn)
        tid = task["id"]
        html = pages.task(task, None)
        self.assertIn("Skip this night", html)
        self.assertNotIn("id=edit-task", html)
        for action in ("now", "guide", "save", "resubmit"):
            with self.assertRaises(ValueError):
                web.act(self.cfg, self.conn, tid, {"action": action, "prompt": "edited"})
        web.act(self.cfg, self.conn, tid, {"action": "cancel"})
        with self.assertRaises(ValueError):
            db.requeue(self.conn, tid)
        self.tick()
        run.assert_not_called()
        self.tick(20)
        run.assert_called_once_with(self.cfg, date(2026, 12, 20), progress=ANY)
        self.assertEqual(db.get(self.conn, tid)["status"], "cancelled")

    @patch("elves.soak.run", side_effect=OSError("offline"))
    def test_failed_job_has_receipt_and_is_not_repeated(self, run):
        self.assertEqual(self.tick()["failed"], 1)
        self.tick()
        run.assert_called_once()
        failed, = db.list_tasks(self.conn, "failed")
        self.assertIn("offline", failed["last_error"])
        self.assertIn("offline", Path(failed["result_path"]).read_text())

    @patch("elves.soak._node")
    def test_seeds_coverage_and_bad_game(self, node):
        ids = [f"s{i:02}" for i in range(1, 21)]
        good = {"winner": "allied", "moves": 15}
        node.side_effect = [{"error": "bad stack", "moves": 7}, RuntimeError("timeout")] + [good]*98
        report, error = soak._games(self.cfg, self.root, ids, date(2026, 12, 19), "a"*40, True)
        args = [" ".join(c.args[2:]) for c in node.call_args_list]
        self.assertEqual([a.split()[0] for a in args], [sid for sid in ids for _ in range(5)])
        self.assertEqual(len({a.split()[1] for a in args}), 100)
        self.assertIn("98/100", report)
        self.assertIn(args[0], error)
        self.assertIn(args[1], report)
        self.assertIn("bad stack", report)
        self.assertIn("cached", report)
        node.reset_mock()
        node.side_effect = None
        node.return_value = good
        soak._games(self.cfg, self.root, ids, date(2026, 12, 20), "a"*40, False)
        self.assertFalse(set(args).intersection(" ".join(c.args[2:]) for c in node.call_args_list))

    @patch("elves.soak.urlopen")
    def test_source_pinned_and_scoped_with_offline_fallback(self, get):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz", pax_headers={"comment": "f"*40}) as tar:
            for path in ("packages/hex/src/index.ts", "packages/pl/src/index.ts",
                         "packages/pl/src/../outside.ts", "package.json"):
                tar.addfile(tarfile.TarInfo("panzer-war-main/" + path))
            link = tarfile.TarInfo("panzer-war-main/packages/pl/src/link.ts")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(link)
        get.return_value = io.BytesIO(data.getvalue())
        cache = self.root / "cached.tar.gz"
        self.assertEqual(soak._source(self.root, cache), ("f"*40, False))
        self.assertEqual(len(list(self.root.rglob("*.ts"))), 2)
        self.assertFalse((self.root / "package.json").exists())
        get.side_effect = OSError()
        self.assertEqual(soak._source(self.root / "offline", cache), ("f"*40, True))

    @unittest.skipUnless(shutil.which("node"), "Node required")
    def test_runner_detects_bad_stack_during_a_phase(self):
        if int(subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"])) < 24:
            self.skipTest("Native TypeScript support required")
        for name in ("hex", "pl"):
            (self.root / "packages" / name / "src").mkdir(parents=True)
        (self.root / "packages/hex/src/index.ts").write_text("export const hexKey = () => '0,0';")
        (self.root / "packages/pl/src/index.ts").write_text("""
            export const SCENARIOS = [{id:'s01'}], onMap = () => true, currentScore = () => ({});
            export const newGame = () => ({maxTurns:1, wrecks:{}, units:[], phase:'combat'});
            export const botPlayPhase = s => ({actions:[{t:'move'}], state:{...s,winner:'allied'}});
            export const apply = s => ({ok:true, state:{...s, units:
                [1,2,3,4,5].map(id => ({id,mp:0,side:'allied'}))}});
        """)
        out = subprocess.check_output(["node", soak.RUNNER, "s01", "1"], cwd=self.root)
        game = json.loads(out)
        self.assertIn("Stacking limit", game["error"])
        self.assertEqual(game["moves"], 1)
