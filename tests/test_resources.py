import errno
import sqlite3
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from elves import dash, resources, studio


class ResourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = {"paths": {"db": str(Path(tmp.name) / "queue.db")},
                    "services": {"bhose": {"checks": ["http://127.0.0.1:8787/api/health"],
                                           "entries": ["service.js", "dashboard/server.js"]}}}
        self.t = 3600 * 500000 + 120

    def sample(self, at, stats, processes):
        with patch.object(resources.time, "time", return_value=at), \
                patch.object(resources, "_stats", return_value=stats) as get, \
                patch.object(resources, "_processes", return_value=processes):
            resources.collect(self.cfg)
            get.assert_called_once_with(8787)

    def test_rollup_persists_and_rates_use_elapsed_seconds(self):
        self.assertIsNone(resources.history({}, self.t))
        self.assertEqual(resources.history(self.cfg, self.t)["status"], "waiting")
        self.sample(self.t, (1, True, 1000, 524288), ("a", 105, 42))
        self.assertIsNone(resources.history(self.cfg, self.t)["latest"]["download_mbps"])
        self.sample(self.t + 62, (1, True, 7751000, 550000), ("a", 100, 6242))
        history = resources.history(self.cfg, self.t + 65)
        self.assertEqual(history["latest"]["download_mbps"], 1)
        self.assertEqual(history["latest"]["write_bps"], 100)
        self.assertEqual(history["hours"][0], dict(at=self.t - 120, downloaded_bytes=7750000,
                         written_bytes=6200, download_seconds=62, write_seconds=62,
                         peak_memory_bytes=105, db_bytes=550000))
        html = dash.resource_panel(history)
        self.assertIn("1.00 Mbps", html)
        self.assertIn("100 B/s", html)
        self.assertIn("Hourly usage", html)
        self.assertEqual(html.count("<svg"), 4)
        stale = resources.history(self.cfg, self.t + 190)
        self.assertEqual(stale["status"], "stale")
        self.assertIn("Samples overdue", dash.resource_panel(stale))
        self.assertFalse(Path(self.cfg["paths"]["db"]).exists())

    def test_web_restart_does_not_turn_a_gap_between_batches_into_a_zero_rate(self):
        self.sample(self.t, (1, True, 100, 5), ("a", 10, 0))
        self.sample(self.t + 60, (1, True, 700, 6), ("a", 15, 600))
        self.sample(self.t + 62, (1, True, 710, 6), ("a", 15, 600))
        self.assertEqual(resources.history(self.cfg, self.t + 62)["latest"]["write_bps"], 10)
        self.sample(self.t + 122, (1, True, 1320, 7), ("a", 15, 1220))
        data = resources.history(self.cfg, self.t + 122)
        self.assertEqual(data["latest"]["write_bps"], 10)
        self.assertEqual(data["hours"][0]["written_bytes"], 1220)
        self.assertEqual(len(data["minutes"]), 3)

    def test_resets_cannot_spike_and_gaps_are_not_counted_as_zeroes(self):
        self.sample(self.t, (1, True, 8, 5), ("a", 10, 100))
        self.sample(self.t + 60, (2, True, 1000, 6), ("b", 35, 210))
        self.sample(self.t + 120, (2, True, 4, 7), ("b", 40, 90))
        self.sample(self.t + 360, (2, False, 800, 8), ("b", 30, 1500))
        summary = resources.history(self.cfg, self.t + 360)
        self.assertEqual(summary["status"], "disconnected")
        self.assertIsNone(summary["hours"][0]["written_bytes"])
        self.assertIsNone(summary["hours"][0]["downloaded_bytes"])
        self.sample(self.t + 420, (2, True, 800, 9), ("b", 20, 1500))
        idle = resources.history(self.cfg, self.t + 420)
        self.assertEqual(idle["latest"]["download_mbps"], 0)
        self.assertEqual(idle["hours"][0]["write_seconds"], 60)
        self.assertEqual(idle["hours"][0]["written_bytes"], 0)

    def test_stats_failure_is_isolated_and_history_is_bounded(self):
        self.sample(self.t - 2 * resources.DAY, (1, True, 2000, 300), ("a", 200, 99))
        with patch.object(resources.time, "time", return_value=self.t), \
                patch.object(resources, "_stats", side_effect=TimeoutError), \
                patch.object(resources, "_processes", side_effect=OSError):
            resources.collect(self.cfg)
        data = resources.history(self.cfg, self.t)
        self.assertEqual(data["status"], "unavailable")
        self.assertIn("Stats unavailable", dash.resource_panel(data))
        conn = sqlite3.connect(resources._path(self.cfg))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT count(*) FROM samples").fetchone()[0], 1)

    def test_process_usage_includes_service_and_dashboard(self):
        with patch.object(resources.sys, "platform", "darwin"), \
                patch.object(resources.subprocess, "run", side_effect=[
                    CompletedProcess([], 0, stdout=f"  pid = {pid}\n") for pid in (31, 32)]), \
                patch.object(resources, "_usage", side_effect=lambda pid: (pid, 10, 25)):
            self.assertEqual(resources._processes(2), ("31,32", 20, 50))

    def test_launchd_retries_pending_unload_only(self):
        with patch.object(studio, "_launch", side_effect=[
                CompletedProcess([], code) for code in (errno.EIO, 0, errno.EACCES)]), \
                patch.object(studio.time, "sleep") as pause:
            studio._bootstrap("gui/1", Path("test.plist"))
            pause.assert_called_once()
            with self.assertRaises(studio.ServiceError):
                studio._bootstrap("gui/1", Path("test.plist"))
