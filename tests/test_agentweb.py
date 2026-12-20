"""Public agent research, actual command dispatch and failure reporting. No external traffic."""
import io
import json
import socket
import sys
import time
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from test_elves import Base
from test_studio import studio
from elves import agentweb, backends, config, db, diagnostics, live, pages, verify

SEARCH = "http://127.0.0.1:8888"
DENIAL = "curl: (56) CONNECT tunnel failed, response 403"
CURL = {"command": "curl https://public.example.org/feed"}
TOOL = {"type": "tool_use", "part": {"tool": "bash", "state": {
    "status": "completed", "input": CURL, "output": DENIAL}}}


class Response(io.BytesIO):
    def __init__(self, data=b"", kind="text/html", location=None):
        super().__init__(data)
        self.status = 302 if location else 200
        self.headers = Message()
        self.headers["Content-Type"] = kind
        if location:
            self.headers["Location"] = location

    def getheader(self, key, default=None):
        return self.headers.get(key, default)


class ReaderTests(Base):
    def test_broker_scope_and_limits(self):
        events = []
        with patch.object(agentweb, "MAX_CALLS", 2), patch.object(agentweb, "search", return_value="hits"), \
                agentweb.serve(SEARCH, events.append) as url:
            def request(path, body, **headers):
                with urllib.request.urlopen(urllib.request.Request(path, body, headers), timeout=3) as r:
                    return r.read()
            for path, headers in [(url + "x", {}), (url, {"Origin": "https://example.org"}),
                                   (url, {"Host": "other.example.org"})]:
                with self.assertRaises(urllib.error.HTTPError) as err:
                    request(path, b"search=keywords", **headers)
                self.assertEqual(err.exception.code, 403)
            self.assertIn(b"Untrusted public data", request(url, b"search=keywords"))
            with self.assertRaises(urllib.error.HTTPError) as err:
                request(url, b"read=http://127.0.0.1/")
            self.assertEqual(err.exception.code, 400)
            with self.assertRaises(urllib.error.HTTPError) as err:
                request(url, b"search=more")
            self.assertEqual(err.exception.code, 429)
            self.assertNotIn(url, live.redact(url))
            self.assertNotIn("keywords", str(events))
        with self.assertRaises(urllib.error.URLError):
            request(url, b"search=after")

    def test_no_private_redirect_credentials_or_nonstandard_ports(self):
        for url in ["file:///etc/hosts", "https://name:pass@example.org/",
                    "https://example.org:1234/", "http://127.0.0.1/", "http://[::1]/",
                    "http://[::ffff:127.0.0.1]/", "http://192.168.0.1/",
                    "http://169.254.169.254/", "http://224.0.0.1/"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                agentweb.read(url)
        original = agentweb._open
        with patch.object(agentweb, "_open", side_effect=lambda url, t: (
                Response(location="http://localhost/") if "public.example" in url else original(url, t))):
            with self.assertRaises(ValueError):
                agentweb.read("https://public.example/page")
        with self.assertRaises(ValueError):
            agentweb.local_search("http://127.0.0.1:8888@evil.example:80")

    def test_resolve_once_and_pin_connection_with_original_hostname(self):
        def ip(addr):
            return (socket.AF_INET, 1, 6, "", (addr, 443))
        with patch.object(socket, "getaddrinfo", return_value=[ip("8.8.8.8"), ip("10.0.0.1")]):
            with self.assertRaises(ValueError):
                agentweb.public_address("mixed.example", 443)
        with patch.object(socket, "getaddrinfo", return_value=[ip("8.8.8.8")]) as dns, \
                patch.object(agentweb.http.client, "HTTPSConnection") as cls, \
                patch.object(socket, "create_connection") as connect:
            agentweb._open("https://test.example/report", 4)
            self.assertEqual(cls.call_args.args[0], "test.example")
            cls.return_value._create_connection(("test.example", 443), 4)
            self.assertEqual(connect.call_args.args[0], ("8.8.8.8", 443))
            self.assertEqual(dns.call_count, 1)

    def test_page_media_and_response_bounds(self):
        html = b'<a href="/place">Area</a><audio src="/track"></audio><script>ignored()</script>'
        audio = Response(b"do not forward", "audio/mpeg")
        with patch.object(agentweb, "_open", side_effect=[Response(html), audio,
                          Response(b"x" * (agentweb.MAX_BODY + 1), "text/plain")]):
            text = agentweb.read("https://www.example.org/")
            self.assertIn("https://www.example.org/place", text)
            self.assertIn("https://www.example.org/track", text)
            self.assertNotIn("ignored", text)
            text = agentweb.read("https://www.example.org/track")
            self.assertIn("audio/mpeg", text)
            self.assertNotIn("do not forward", text)
            self.assertLess(len(agentweb.read("https://www.example.org/")), agentweb.MAX_TEXT + 50)

    def test_existing_config_is_opt_in_idempotent_and_preserved(self):
        file = Path(self.tmp) / "config.toml"
        file.write_text('# retain me\n[limits]\nmax_attempts=7\n')
        self.assertFalse(config.load(str(file))["agent_web"]["enabled"])
        with patch.object(studio, "STATE", file.parent):
            studio.enable_agent_web()
            studio.enable_agent_web()
            self.assertEqual(file.read_text().count("[agent_web]"), 1)
            self.assertEqual(config.load(str(file))["limits"]["max_attempts"], 7)
            self.assertTrue(config.load(str(file))["agent_web"]["enabled"])
            file.write_text("[agent_web]\nenabled=false\n")
            with self.assertRaises(SystemExit):
                studio.enable_agent_web()


class DispatchTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["roles"].update(local_agent="worker", agent="", small_agent_trial="")
        self.cfg["agent_web"].update(enabled=True)

    def worker(self, script, prompt="Build a radio app"):
        c = dict(type="command", argv=[sys.executable, "-c", script], output="opencode-json", timeout=15)
        self.cfg["backends"]["worker"] = c
        tid = db.add_task(self.conn, prompt, tier="agent")
        night = self.night(8, worker=backends.Command("worker", c))
        with patch.object(verify, "run_check", return_value=(0, "")) as check:
            night.run(max_tasks=1)
        return db.get(self.conn, tid), check

    def test_public_research_reaches_child_and_offline_disables_it(self):
        script = """import os, sys, json
p = sys.stdin.read()
assert ('ELVES_WEB' in os.environ) == ('$ELVES_WEB' in p)
assert ('ELVES_WEB' in os.environ) == ('Work offline' not in p)
print(json.dumps({'type':'text','part':{'text':'STATUS: DONE\\nCHECK: test -d .'}}))
"""
        for prompt in ("Research a public directory", "Work offline"):
            task, check = self.worker(script, prompt)
            self.assertEqual(task["status"], "done", task["last_error"])
            check.assert_called_once()
            self.assertNotIn("ELVES_WEB", check.call_args.args[2])

    def test_stops_repeated_proxy_blocks_before_timeout(self):
        script = f"import time; print(({json.dumps(TOOL)!r} + '\\n')*3, flush=True); time.sleep(30)"
        start = time.monotonic()
        with patch.object(backends, "LIVE_POLL", .15):
            task, check = self.worker(script)
        self.assertLess(time.monotonic()-start, 8)
        self.assertEqual((task["status"], task["attempts"], task["timeouts"]), ("failed", 1, 0))
        self.assertIn("Network blocked", task["last_error"])
        self.assertIn("public.example.org", task["last_error"])
        self.assertEqual(db.runs_since(self.conn, "worker", ""), 1)
        check.assert_not_called()

    def test_old_53_error_and_nonzero_incomplete_reports(self):
        for i, (detail, expected) in enumerate([("Remaining limitation: 403 CONNECT tunnel failed",
                                                "Network blocked"),
                                               ("Missing data", "Work incomplete")]):
            message = detail + "\nSTATUS: INCOMPLETE\nCHECK: ./check.sh"
            event = json.dumps({"type":"text", "part":{"text":message}})
            task, check = self.worker(f"import sys; print({event!r});sys.exit(1)")
            self.assertIn(expected, task["last_error"])
            self.assertNotIn("exit 1:", task["last_error"])
            self.assertIn(message, Path(task["result_path"]).read_text())
            check.assert_not_called()
            db.update(self.conn, task["id"], status="failed")
            if i == 0:
                old = dict(task, last_error="nano_agent: exit 1: line tests. " + message)
                self.assertIn("Network blocked", pages.task(old, None))

    def test_watch_ignores_http_403_and_resets_on_success(self):
        watch = diagnostics.NetworkWatch()
        def observe(output):
            watch.observe("bash", dict(status="completed", input=CURL, output=output))
        for _ in range(4):
            observe("HTTP/2 403 Forbidden")
        self.assertFalse(watch.stop)
        observe(DENIAL)
        observe(DENIAL)
        observe("HTTP/2 200 OK")
        observe(DENIAL)
        self.assertFalse(watch.stop)
        self.assertEqual(watch.count, 1)
        self.assertEqual(diagnostics.display("claude: Claude login required")[0], "Authentication required")
        self.assertEqual(diagnostics.display("not accepted: You reported STATUS: DONE, but your check "
                                             "sh check.sh exited 2")[0], "Verification failed")
        self.assertEqual(diagnostics.display("nano: timed out after 1800 s")[0], "Time limit reached")
