"""Exercise real workspace files, repositories and both dashboard listeners."""
import io
import ipaddress
import os
import stat
import subprocess
import tempfile
import threading
import unittest
import zipfile
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from elves import artifacts, config, db, web


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        with mock.patch.object(config, "find_config", return_value=None):
            self.cfg = config.load()
        self.cfg["paths"] = {k: str(self.tmp / k) for k in ("db", "work", "results", "attachments")}
        self.root = self.tmp / "work/1"
        self.root.mkdir(parents=True)
        report = self.tmp / "results/1.md"
        report.parent.mkdir()
        report.write_text("# Original report\n")
        c = db.connect(self.cfg["paths"]["db"])
        db.add_task(c, "Make something", tier="agent")
        db.update(c, 1, status="done", result_path=str(report))
        db.add_task(c, "Just text", tier="local")
        c.close()
        self.name = "reports/Δ #1 & 2.md"
        self.text = "# Findings\n\n<script>alert(1)</script>\n\n[x](javascript:alert)"
        (self.root / "reports").mkdir()
        (self.root / self.name).write_text(self.text)
        self.base = "/t/1/artifacts"

    def server(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def request(path, cookie="", post=""):
            client = HTTPConnection(*srv.server_address, timeout=10)
            try:
                client.request("POST" if post else "GET", path, post, {"Cookie": cookie})
                r = client.getresponse()
                return r.status, r.read(), r.headers
            finally:
                client.close()
        return request

    def main(self):
        get = self.server(web.make_handler(self.cfg, "test-token"))
        cookie = get("/login", post="token=test-token")[2]["Set-Cookie"].split(";")[0]
        return lambda path: get(path, cookie)

    def test_access(self):
        get = self.server(web.make_handler(self.cfg, "test-token"))
        view = self.server(web.make_view_handler(self.cfg, "read-only"))
        cookie = view("/login", post="token=read-only")[2]["Set-Cookie"].split(";")[0]
        for url in ("", "/file/" + quote(self.name), "/workspace.zip", "/diff",
                    "/preview/" + quote(self.name), "/report.md", "/changes.patch"):
            self.assertEqual(get(self.base + url)[0], 303)
            self.assertEqual(view(self.base + url, cookie)[0], 404)
        self.assertNotIn(b'id=artifacts', view("/t/1", cookie)[1])
        with mock.patch.object(web, "_view_subnet", return_value=ipaddress.ip_network("127.0.0.0/8")):
            self.cfg["web"]["view_lan_control"] = True
            lan = self.server(web.make_view_handler(self.cfg, "test-view"))
        self.assertIn(b"id=artifacts", lan("/t/1")[1])
        self.assertEqual(lan(self.base + "/file/" + quote(self.name))[1], self.text.encode())
        self.assertEqual(lan("/t/2/artifacts/workspace.zip")[0], 404)
        self.assertEqual(lan("/t/999/artifacts")[0], 404)

    def test_preview_download_and_search(self):
        get = self.main()
        for i in range(6):
            (self.root / f"file{i}.txt").write_text("hi")
        (self.root / "table.csv").write_text('one,two\n"<script>",3\n')
        (self.root / "a.html").write_text("<script>alert(1)</script>")
        page = get("/t/1")[1]
        self.assertIn(b"View all 9 files", page)
        self.assertNotIn(b"View diff", page)
        self.assertIn(b"Download ZIP", page)
        self.assertIn(quote(self.name).encode(), page)
        self.assertNotIn(b"file1.txt", get(self.base + "?q=reports")[1])
        self.assertEqual(get(self.base + "/report.md")[1], b"# Original report\n")
        code, text, hdr = get(self.base + "/preview/" + quote(self.name))
        self.assertEqual(code, 200)
        self.assertIn(b"<h1>Findings</h1>", text)
        self.assertNotIn(b"<script>alert", text)
        self.assertNotIn(b"javascript:alert", text)
        self.assertIn("frame-ancestors 'none'", hdr["Content-Security-Policy"])
        self.assertIn(b"<td>&lt;script&gt;</td>", get(self.base + "/preview/table.csv")[1])
        self.assertIn(b"&lt;script&gt;", get(self.base + "/preview/a.html")[1])
        code, data, h = get(self.base + "/file/" + quote(self.name))
        self.assertEqual((code, data), (200, self.text.encode()))
        self.assertIn(quote(Path(self.name).name), h["Content-Disposition"])
        self.assertEqual(h["Content-Type"], "application/octet-stream")
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", h["Cache-Control"])
        with mock.patch.object(artifacts, "MAX_PREVIEW", 9):
            self.assertIn(b"Preview shortened", get(self.base + "/preview/" + quote(self.name))[1])

    def test_zip_and_file_share_boundary(self):
        get = self.main()
        outside = self.tmp / "private.txt"
        outside.write_text("not an artifact")
        (self.root / "linked").symlink_to(self.tmp)
        (self.root / "soft.txt").symlink_to(outside)
        (self.root / "hard.txt").hardlink_to(outside)
        os.mkfifo(self.root / "pipe")
        private = [".cache/item", "input/file", ".git/config", "node_modules/lib.js", "priv.key",
                   "venv/test", ".env", "secrets.json", "temp.gitdir/hooks/post", "bad\\name"]
        for name in private:
            f = self.root / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("omit")
        for name in private + ["./private.txt", "..%2f..%2fprivate.txt", "%2Fetc%2Fhosts",
                               "soft.txt", "hard.txt", "linked/private.txt", "pipe", "%00", "%ff"]:
            self.assertEqual(get(self.base + "/file/" + name)[0], 404, name)
        (self.root / "run.sh").write_bytes(b"#!/bin/sh\n")
        (self.root / "run.sh").chmod(0o700)
        code, data, hdr = get(self.base + "/workspace.zip")
        self.assertEqual((code, hdr["Content-Type"]), (200, "application/zip"))
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(set(z.namelist()), {self.name, "run.sh"})
            self.assertEqual(z.read(self.name), self.text.encode())
            self.assertTrue(z.getinfo("run.sh").external_attr >> 16 & stat.S_IXUSR)
        with mock.patch.object(artifacts, "MAX_ZIP", 1):
            self.assertEqual(get(self.base + "/workspace.zip")[0], 413)
        with mock.patch.object(artifacts, "MAX_FILES", 1):
            self.assertTrue(artifacts.catalog(self.root).limited)
            self.assertEqual(get(self.base + "/workspace.zip")[0], 413)
        self.root.rename(self.tmp / "moved")
        self.root.symlink_to(self.tmp)
        self.assertEqual(get(self.base + "/file/private.txt")[0], 404)
        self.assertEqual(get(self.base + "/workspace.zip")[0], 404)

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=test", "-c", "user.email=a@example.org",
                                        "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                                        *args], cwd=self.root)

    def commit(self, subject):
        self.git("add", "-A")
        self.git("commit", "-qm", subject)

    def test_all_attempts_diff_and_patch(self):
        get = self.main()
        self.git("init", "-q")
        (self.root / "before").write_text("old\n")
        self.commit("Source baseline")
        (self.root / "before").unlink()
        (self.root / "first").write_text("<iframe>\n")
        (self.root / ".env").write_text("private value\n")
        (self.root / "link").symlink_to("/private/link")
        self.commit("Task 1: first try")
        (self.root / "second").write_text("another line\n")
        self.commit("Task 1: next try (attempt 2)")
        self.assertIn(b"View diff", get("/t/1")[1])
        code, html, _ = get(self.base + "/diff")
        self.assertEqual(code, 200)
        self.assertIn(b"3 changed files", html)
        self.assertIn(b"+&lt;iframe&gt;", html)
        self.assertNotIn(b"<iframe>", html)
        patch = get(self.base + "/changes.patch")[1]
        self.assertEqual(patch, self.git("diff", "--binary", "HEAD~2", "HEAD", "--", "before", "first", "second"))
        with mock.patch.object(artifacts, "MAX_DIFF", 10):
            self.assertEqual(get(self.base + "/diff")[0], 413)

    def test_root_commit_and_missing_git(self):
        get = self.main()
        self.assertEqual(get(self.base + "/diff")[0], 404)
        self.git("init", "-q")
        self.commit("Task 1: made a report")
        self.assertIn(b"+# Findings", get(self.base + "/changes.patch")[1])
