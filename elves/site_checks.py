"""Independent Night Elves checks. All exploratory writes go to a disposable server."""
from __future__ import annotations

import copy
import http.client
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import db, live, studio

ROOT = Path(__file__).resolve().parent.parent
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CASES = ("browser", "workflow", "suite")


def phone_report(cfg, outcome):
    if outcome not in ("ok", "dashboard", "workflow", "connection", "overflow"):
        return False
    with closing(db.connect(cfg["paths"]["db"])) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO phone_check VALUES (1,?,?)", (db.iso(), outcome))
    return True


def phone_status(conn):
    row = conn.execute("SELECT observed_at,outcome FROM phone_check WHERE id=1").fetchone()
    if not row:
        return "iPhone via Tailscale · awaiting a visit to the queue"
    seen = datetime.fromisoformat(row[0]).astimezone()
    result = "passed" if row[1] == "ok" else f"issue with {row[1]}"
    age = "Last observation" if datetime.now().astimezone() - seen > timedelta(days=1) else "Observed"
    return f"iPhone via Tailscale · {age} {seen:%b %d at %H:%M} · {result}"


def endpoints(cfg, step):
    web = cfg["web"]
    # No session or API credentials leave loopback. Serve identifies this Mac
    # separately from the phone, so a sign-in form is a valid route response.
    url = urlsplit(web["public_url"])
    if url.hostname and url.hostname.endswith(".ts.net") and url.scheme == "https":
        with closing(http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=12)) as conn:
            conn.request("GET", "/")
            response = conn.getresponse()
            html = response.read(512000)
            if response.status != 200 or b"Night Elves" not in html or not (
                    b"action=/login" in html or b"id=new-task" in html):
                raise ValueError("The Tailscale HTTPS route did not return Night Elves.")
        step("Reached Night Elves over Tailscale HTTPS from the Studio")
    if web.get("view_lan_control") and web.get("view_lan_subnet") and web.get("view_port"):
        net = ipaddress.ip_network(web["view_lan_subnet"], strict=False)
        interfaces = subprocess.check_output(["/sbin/ifconfig", "-a"], text=True, timeout=8)
        addr = next((s for s in re.findall(r"\binet ([0-9.]+)", interfaces)
                     if ipaddress.ip_address(s) in net), None)
        if not addr:
            raise ValueError("Studio has no interface on the configured home subnet.")
        with closing(http.client.HTTPConnection(addr, web["view_port"], timeout=8)) as conn:
            conn.request("GET", "/")
            response = conn.getresponse()
            html = response.read(512000)
            if response.status != 200 or b"id=new-task" not in html or (
                    cfg["push"]["lan_prompt_targets"] and b"id=push_target" not in html):
                raise ValueError("LAN queue is missing its configured task or GitHub controls.")
        step("Verified LAN access to the queue and its configured permissions")


class Failure(ValueError):
    def __init__(self, case, symptom, detail):
        self.case, self.signature = case, case + "/" + symptom[:160]
        super().__init__(f"{case} · {detail}")


def environment(home):
    return dict(PATH=studio.PATH, HOME=str(home), PYTHON=sys.executable, CHROME=CHROME,
                ELVES_PROBE_SCREENSHOT=str(Path(home) / "phone.png"),
                GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1",
                GIT_AUTHOR_NAME="Night Elves", GIT_COMMITTER_NAME="Night Elves",
                GIT_AUTHOR_EMAIL="night-elves@localhost", GIT_COMMITTER_EMAIL="night-elves@localhost")


def probe(root, seed, case, step, observe=None):
    commands = {"browser": [sys.executable, "-B", "e2e/soak_test.py", str(seed)],
                "workflow": [studio.NODE, "e2e/live.test.mjs"],
                "suite": [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]}
    # macOS allows sandboxed writes under /tmp and /var/folders. The test
    # suite deliberately verifies that the simulated home is outside both.
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".elves-test-home-") as home:
        result = subprocess.run(commands[case], cwd=root, env=environment(home), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=240, text=True, errors="replace")
        output = result.stdout
        if result.returncode:
            # Only stable application assertions qualify. Tool crashes, login
            # failures, machine/network outages and timeouts are operational.
            match = re.search(r"(?m)^(?:FAIL: |RuntimeError: Browser |AssertionError: |Error: )(.+)", output)
            tail = live.redact(output.strip()[-420:])
            if not match or re.search(r"(?i)closed|browserType|ECONN|launching>|executable doesn't exist", output[-1200:]):
                raise ValueError(f"{case} could not run. {tail}")
            symptom = re.sub(r"\d+", "#", match[1])
            raise Failure(case, symptom, live.redact(match[1])[:200] + " " + tail[-220:])
        if case == "browser":
            stats = json.loads(next(x[9:] for x in output.splitlines() if x.startswith("EXPLORED ")))
            plan = stats["plan"]
            step(f"Passed {stats['steps']} browser steps at {plan['widths']} px · " + ", ".join(plan["flows"]))
            if observe:
                observe(stats, Path(home) / "phone.png")
        elif case == "suite":
            count = re.search(r"Ran (\d+) tests", output)
            if not count or not int(count[1]) or not re.search(r"(?m)^OK\b", output):
                raise ValueError("No successful unit test report.")
            step(f"Passed the Python test suite ({count[1]} tests)")
        else:
            if not re.search(r"(?m)^PASS$", output):
                raise ValueError("No successful live workflow report.")
            step("Verified the active flowchart, growing session log and Run now behavior")


def ux_review(cfg, conn, tid, step, stats, image):
    """Local visual review of a synthetic page. Its suggestions never grant a write."""
    from . import backends, dispatcher
    name = cfg["roles"].get("local_vision") or cfg["roles"]["local"]
    model = copy.deepcopy(cfg["backends"].get(name, {}))
    if (model.get("type") != "openai_compat" or not model.get("enabled", True)
            or urlsplit(model.get("base_url", "")).hostname not in ("127.0.0.1", "localhost", "::1")):
        step("Usability review skipped · no loopback model configured")
        return
    model.update(timeout=90, max_tokens=2048)
    worker = dispatcher.Night(cfg, conn, {name: backends.OpenAICompat(name, model)})
    try:
        if not worker.ok(name):
            step("Usability review deferred by model availability")
            return
        attachments = [image] if model.get("vision") and image.is_file() else []
        focus = ["unnecessary permission prompts", "tap targets and phone readability",
                 "confusing wording or unclear actions", "retry and scheduling friction"][tid % 4]
        reply = worker.call(name, tid, "usability", json.dumps(stats, ensure_ascii=False),
            f"Review this synthetic Night Elves UI. Look beyond the scripted checks, especially {focus}. "
            "Use the measured phone touchHeights in CSS pixels including clickable labels. Never estimate "
            "sizes from the image. Other layout warnings may be for desktop. "
            "Name up to two concrete visible usability problems with their precise location and suggested "
            "improvements. Do not invent faults. If none, say so. Use plain text under 90 words.", files=attachments)
        step(f"Advisory usability review ({name}) · " + " ".join(live.redact(reply).split())[:750])
    except (backends.BackendError, OSError, ValueError) as exc:
        step(f"Usability review unavailable ({type(exc).__name__})")


def exercise(cfg, conn, tid, step):
    from . import site_repairs
    seed = tid
    step(f"Testing an isolated queue with seed {seed}")
    observe = lambda stats, image: ux_review(cfg, conn, tid, step, stats, image)
    for case in CASES:
        try:
            probe(ROOT, seed, case, step, observe)
        except Failure as problem:
            step(f"Replaying {problem.signature} in a fresh process")
            try:
                probe(ROOT, seed, case, step)
            except Failure as repeat:
                if repeat.signature == problem.signature and cfg["jobs"]["night_elves_repair"]:
                    repair = site_repairs.queue(cfg, conn, tid, seed, problem)
                    step(f"Reproduced on the same revision · automatic repair #{repair}")
                raise
            step("Failure did not reproduce · no code change authorized")
            raise problem
    step(phone_status(conn))
    endpoints(cfg, step)
