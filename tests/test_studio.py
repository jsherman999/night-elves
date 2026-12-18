"""Fresh Studio configuration, launch paths and real dispatcher policy. No live queue."""
from pathlib import Path
import importlib.util
import json
import os
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from elves import backends, config, db, dispatcher, workflow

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

    def test_model_identity_checks(self):
        import io
        responses = [io.BytesIO(json.dumps({"data":[{"id":m}]}).encode())
                     for m in ("mistral-5-nano", "inkling-2-mini-metal", "qwen4-35b-a3b")]
        with patch.object(studio, "urlopen", side_effect=responses):
            studio.check(self.cfg)
        with patch.object(studio, "urlopen", return_value=io.BytesIO(b'{"data":[]}')):
            with self.assertRaisesRegex(SystemExit, "does not offer"):
                studio.check(self.cfg)
