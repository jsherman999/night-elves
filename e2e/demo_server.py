"""A night-elves web server on a throwaway queue, with one agent task that walks through the
workflow by itself while its session log grows: for trying the live workflow by hand, and for
the browser test (live.test.mjs).

    .venv/bin/python e2e/demo_server.py [PORT] [STEP_SECONDS]

It prints `READY <port> <task id> <cookie>` once it is serving. The sign-in token is
demo-token-0123456789."""
import hashlib, hmac, os, sys, tempfile, threading, time
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from elves import config, db, live, web, workflow  # noqa: E402

TOKEN = "demo-token-0123456789"
STEPS = [("agent_local", "nano_agent is working on it (attempt 1)", "nano_agent",
          ["$ git clone https://example.org/repo.git", "  Cloning into 'repo'...",
           "[read] repo/README.md", "Reading the code to find the web page module."]),
         ("check", "night-elves is running the CHECK: sh check.sh", None,
          ["check exited 0", "Ran 12 tests in 0.4s", "OK"]),
         ("agent_review", "codex is reading the workspace", "codex",
          ["codex: review call started", "$ cat repo/elves/live.py", "PASS"])]


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    step = float(sys.argv[2]) if len(sys.argv) > 2 else 3.0
    tmp = tempfile.mkdtemp(prefix="elves-demo-")
    cfg = workflow.example()
    cfg["paths"] = {"db": os.path.join(tmp, "q.db"), "results": os.path.join(tmp, "results"),
                    "work": os.path.join(tmp, "work"), "attachments": os.path.join(tmp, "att")}
    conn = db.connect(cfg["paths"]["db"])
    tid = db.add_task(conn, "Add a live workflow view to the task page", tier="agent")
    db.update(conn, tid, status="running", backend="nano_agent")
    live.event(cfg, tid, "#%d plan=None exec=nano_agent review=codex" % tid)
    srv = ThreadingHTTPServer(("127.0.0.1", port), web.make_handler(cfg, TOKEN))

    def walk():
        c = db.connect(cfg["paths"]["db"])
        i = 0
        while True:
            node, label, backend, lines = STEPS[i % len(STEPS)]
            live.set_stage(cfg, c, tid, node, label, backend)
            for line in lines:
                live.append(cfg, tid, line)
                time.sleep(step / (len(lines) + 1))
            time.sleep(step / (len(lines) + 1))
            i += 1

    threading.Thread(target=walk, daemon=True).start()
    cookie = "elves=" + hmac.new(TOKEN.encode(), b"night-elves web session", hashlib.sha256).hexdigest()
    print(f"READY {srv.server_port} {tid} {cookie}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    with mock.patch.object(config, "find_config", return_value=None):
        main()
