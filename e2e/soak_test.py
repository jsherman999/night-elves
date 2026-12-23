"""Exercise the production phone controller against a temporary queue and simulated worker."""
import hashlib
import hmac
import json
import os
import random
import sys
import tempfile
import threading
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from elves import config, dash, db, github_app, live, publish, site_soak, web

TARGET = "alice/night-elves-soak@main"
TOKEN = "browser-test-token"
SESSION = hmac.new(TOKEN.encode(), b"night-elves web session", hashlib.sha256).hexdigest()


def worker(cfg, conn, deadline):
    def process(t):
        assert db.next_task(conn, due_only=True) is None
        assert db.claim(conn, t["id"], "running", t)
        tid = t["id"]
        changes = {}
        if t["tier"] == "agent":
            assert t["push_target"] == TARGET
            changes.update(publish_state="verified", publish_target=TARGET, publish_oid="f"*40, push_target=None)
        else:
            file = Path(cfg["paths"]["results"]) / f"{tid}.md"
            file.parent.mkdir(exist_ok=True)
            file.write_text("## Result (fixture)\n\n42\n\n## Review\n\nPASS\n")
            changes["result_path"] = str(file)
        live.event(cfg, tid, "== run over: done")
        db.record_spend(conn, "fixture", tid, "execute", 0, 0)
        db.update(conn, tid, status="done", backend="fixture", **changes)
        return "done"
    return process


def main(root):
    cfg = config.load()
    cfg["paths"] = {name: str(root / name) for name in ("work", "db", "results", "attachments")}
    cfg["github"]["owner"] = "alice"
    cfg["push"].update(owners=["alice"], github_app=True, prompt_targets=True)
    cfg["jobs"]["night_elves_soak"] = TARGET
    conn = db.connect(cfg["paths"]["db"])
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(cfg, TOKEN))
    cfg["web"]["port"] = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        site_soak.tick(cfg, conn, [web.COOKIE, SESSION],
                       datetime.now().replace(hour=1, minute=1, second=0).astimezone())
        parent = db.get(conn, 1)
        print(Path(parent["result_path"]).read_text())
        assert parent["status"] == "done", parent["last_error"]
        assert conn.execute("SELECT count(*) FROM tasks WHERE parent_id=1").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM spend WHERE role='execute'").fetchone()[0] == 3
        seed = int(sys.argv[1]) if len(sys.argv) > 1 else 70
        rng = random.Random(seed)
        flows = ["lifecycle", "permission", "destination"]
        rng.shuffle(flows)
        plan = dict(seed=seed, flows=flows, widths=[360, 1280, rng.choice([375,390,412,430])],
                    choices=[rng.randrange(100) for _ in range(8)],
                    screenshot=os.environ.get("ELVES_PROBE_SCREENSHOT"),
                    prompt=rng.choice(["Change alice/night-elves-soak and push to main.",
                                       "Fix the test. Push to alice/night-elves-soak once tests pass.",
                                       "Improve it, then push to alice/night-elves-soak@main."]))
        result = site_soak.browser(cfg, [web.COOKIE, SESSION], "explore", plan=plan)
        plan.pop("screenshot")
        print("EXPLORED", json.dumps(dict(plan=plan, **result)))
    finally:
        server.shutdown()
        server.server_close()
        conn.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root, patch.object(config,"find_config",return_value=None), \
            patch.object(dash, "services", return_value=[]), patch.object(github_app, "installation"), \
            patch.object(publish, "suggest", return_value=TARGET), patch.object(site_soak, "child_worker", worker):
        main(Path(root))
