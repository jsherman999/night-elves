"""Fresh Studio configuration, launch paths and real dispatcher policy. No live queue."""
from pathlib import Path
import importlib.util
import json
import os
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from elves import backends, config, dash, db, dispatcher, policy, workflow

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("studio", ROOT / "scripts/studio.py")
studio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(studio)


class StudioTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory(prefix="night elves ")
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.state = self.home / ".night-elves"
        for change in (patch.dict(os.environ, {"HOME": str(self.home)}),
                       patch.multiple(studio, HOME=self.home, STATE=self.state)):
            change.start()
            self.addCleanup(change.stop)
        studio.install_files()
        self.cfg = config.load(str(self.state / "config.toml"))

    def test_idempotent_setup(self):
        env = self.state / "env"
        self.assertEqual(env.stat().st_mode & 0o077, 0)
        self.assertTrue(env.read_text().startswith("export ELVES_TOKEN="))
        for name in ("config.toml", "opencode.json", "srt-settings.json"):
            with (self.state / name).open("a") as f:
                f.write("\n")
        existing = {p: p.read_bytes() for p in self.state.iterdir()}
        studio.install_files()
        for p, original in existing.items():
            self.assertEqual(p.read_bytes(), original)
        self.assertFalse((self.state / "queue.db").exists())

    def test_plists_use_real_paths_and_preserve_customizations(self):
        with patch.object(studio.subprocess, "call", return_value=1), \
             patch.object(studio.subprocess, "run") as boot:
            studio.install_agents()
            self.assertEqual(boot.call_count, 3)
            folder = self.home / "Library/LaunchAgents"
            for p in folder.glob("*.plist"):
                job = plistlib.loads(p.read_bytes())
                self.assertEqual(job["Label"], p.stem)
                self.assertEqual(Path(job["StandardOutPath"]).parent, self.state)
                self.assertNotIn("/Users/YOU", p.read_text())
                if p.stem != "com.nightelves.web":
                    self.assertEqual(job["ProgramArguments"][0], str(ROOT / "scripts/nightly.sh"))
            path = folder / "com.nightelves.due.plist"
            job = plistlib.loads(path.read_bytes())
            job["StartInterval"] = 90
            path.write_bytes(plistlib.dumps(job))
            with patch.object(studio.subprocess, "call", return_value=0):
                studio.install_agents()
            self.assertEqual(boot.call_count, 3)
            self.assertEqual(plistlib.loads(path.read_bytes())["StartInterval"], 90)

    def test_queue_uses_installed_providers(self):
        cfg = self.cfg
        oc = json.loads((self.state / "opencode.json").read_text())
        self.assertEqual(oc["model"], "studio-nano/mistral-5-nano")
        self.assertEqual(set(backends.build(cfg)), {"nano", "nano_agent", "nano_vision",
                                                    "qwen4", "inkling_trial"})
        self.assertEqual(cfg["backends"]["nano"]["check_with"], "qwen4")
        conn = db.connect(cfg["paths"]["db"])
        self.addCleanup(conn.close)
        n = dispatcher.Night(cfg, conn, backends.build(cfg))
        for text, tier, expected in [
            ("Implement a Python CLI", "agent", "nano_agent"),
            ("Audit the repository", "agent", "nano_agent"),
            ("Fix a typo in label.py and run pytest", "agent", "inkling_trial"),
            ("Return only a JSON object", "local", "nano"),
        ]:
            task = db.get(conn, db.add_task(conn, text, tier=tier))
            self.assertEqual(n.route(task).executor, expected)
        task = db.get(conn, db.add_task(conn, "Extract exact fields as JSON", tier="local",
                                       files=[{"kind":"pdf", "name":"one.pdf", "pages":1}], vision=True))
        self.assertEqual(n.route(task).executor, "nano_vision")
        n.down.add("nano_vision")
        self.assertEqual(n.route(task).executor, "qwen4")
        self.assertIn("Default · mistral-5-nano", workflow.render(cfg))

    def test_local_workers_have_no_daily_or_lifetime_quota(self):
        cfg = self.cfg
        conn = db.connect(cfg["paths"]["db"])
        self.addCleanup(conn.close)
        for name in ("qwen4_agent", "qwen4_research"):
            self.assertFalse(cfg["backends"][name]["enabled"])
            cfg["backends"][name]["enabled"] = True
        cfg["roles"].update(local_agent_trial="qwen4_agent", local_research_trial="qwen4_research")
        night = dispatcher.Night(cfg, conn, backends.build(cfg))
        local = ("nano_agent", "inkling_trial", "qwen4_agent", "qwen4_research",
                 "nano", "nano_vision", "qwen4")
        for i in range(12):
            tid = db.add_task(conn, f"Prior task {i}")
            for name in local:
                db.record_spend(conn, name, tid, "execute")
        self.assertIsNone(night._trial(db.get(conn, tid), "small_agent_trial"))
        for prompt, name in (("Audit GitHub Pages with Python", "nano_agent"),
                             ("Fix a typo in label.py and run pytest", "inkling_trial"),
                             ("Implement a Python CLI", "qwen4_agent")):
            t = db.get(conn, db.add_task(conn, prompt, tier="agent"))
            self.assertEqual(night.route(t).executor, name)
            self.assertIn("no daily run limit", workflow.Setup(cfg).hours(name))
        self.assertEqual(night._trial(t, "local_research_trial"), "qwen4_research")
        with patch.object(db, "runs_since", side_effect=AssertionError("quota lookup")):
            for name in local:
                self.assertTrue(night.ok(name))
        rows = {b["name"]: b for b in dash.gather(cfg, conn, ping=False)["backends"]}
        for name in local:
            self.assertEqual(rows[name]["state"], "ready")
            self.assertNotIn("trial tasks", rows[name]["limit"])
            if cfg["backends"][name]["type"] == "command":
                self.assertIn("12 runs today · no daily limit", rows[name]["limit"])
        cfg["backends"]["nano_agent"]["window"] = [1, 7]
        afternoon = night.now().replace(hour=14)
        self.assertFalse(policy.available("nano_agent", cfg, conn, None, night.period_start, afternoon))
        self.assertTrue(policy.available("nano_agent", cfg, conn, None, night.period_start, afternoon,
                                         override_hours=True))
        del cfg["backends"]["nano_agent"]["window"]
        night.down.add("nano_agent")
        self.assertFalse(night.ok("nano_agent"))
        cfg["backends"]["nano_agent"]["enabled"] = False
        self.assertFalse(policy.available("nano_agent", cfg, conn, None, night.period_start, night.now()))

    def test_hosted_defaults_and_zero_quota_still_apply(self):
        cfg = self.cfg
        conn = db.connect(cfg["paths"]["db"])
        self.addCleanup(conn.close)
        cfg["backends"]["hosted"] = {"type": "command", "argv": ["example"]}
        night = dispatcher.Night(cfg, conn, backends.build(cfg))
        for _ in range(5):
            self.assertTrue(night.ok("hosted"))
            db.record_spend(conn, "hosted", None, "review")
        self.assertFalse(night.ok("hosted"))
        cfg["backends"]["hosted"]["max_runs_per_night"] = 0
        self.assertEqual(policy.command_limit(cfg["backends"]["hosted"]), 0)
        self.assertFalse(policy.available("hosted", cfg, conn, None, "9999", night.now(),
                                          override_hours=True))

    def test_invalid_run_limits_are_rejected(self):
        p = self.home / "limits.toml"
        for setting in ('max_runs_per_night="none"', 'max_runs_per_night=false',
                        'max_runs_per_night=-1', 'trial_tasks=0', 'trial_tasks=true'):
            with self.subTest(setting=setting):
                p.write_text(f'[backends.worker]\ntype="command"\n{setting}\n')
                with self.assertRaisesRegex(ValueError, setting.split("=")[0]):
                    config.load(str(p))

    def test_model_identity_checks(self):
        import io
        responses = [io.BytesIO(json.dumps({"data":[{"id":m}]}).encode())
                     for m in ("mistral-5-nano", "inkling-2-mini-metal", "qwen4-35b-a3b")]
        with patch.object(studio, "urlopen", side_effect=responses):
            studio.check(self.cfg)
        with patch.object(studio, "urlopen", return_value=io.BytesIO(b'{"data":[]}')):
            with self.assertRaisesRegex(SystemExit, "does not offer"):
                studio.check(self.cfg)
