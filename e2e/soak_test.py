"""Exercise the production phone controller against a temporary queue and simulated worker."""
import hashlib
import hmac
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


def worker(cfg, stop):
    conn = db.connect(cfg["paths"]["db"])
    try:
        while not stop.wait(.15):
            t = db.next_task(conn, due_only=True)
            if not t or not db.claim(conn, t["id"], "running", t):
                continue
            tid = t["id"]
            changes = {}
            if t["tier"] == "agent":
                assert t["push_target"] == TARGET
                changes.update(publish_state="verified", publish_target=TARGET, publish_oid="f"*40, push_target=None)
            live.event(cfg, tid, "== run over: done")
            db.record_spend(conn, "fixture", tid, "execute", 0, 0)
            db.update(conn, tid, status="done", backend="fixture", **changes)
    finally:
        conn.close()


def main(root):
    cfg = config.load()
    cfg["paths"] = {name: str(root / name) for name in ("work", "db", "results", "attachments")}
    cfg["github"]["owner"] = "alice"
    cfg["push"].update(owners=["alice"], github_app=True, prompt_targets=True)
    cfg["jobs"]["night_elves_soak"] = TARGET
    conn = db.connect(cfg["paths"]["db"])
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(cfg, TOKEN))
    cfg["web"]["port"] = server.server_port
    stop = threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    t = threading.Thread(target=worker, args=(cfg, stop), daemon=True)
    t.start()
    try:
        site_soak.tick(cfg, conn, [web.COOKIE, SESSION],
                       datetime.now().replace(hour=1, minute=1, second=0).astimezone())
        parent = db.get(conn, 1)
        print(Path(parent["result_path"]).read_text())
        assert parent["status"] == "done", parent["last_error"]
        assert conn.execute("SELECT count(*) FROM tasks WHERE parent_id=1").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM spend WHERE role='execute'").fetchone()[0] == 3
    finally:
        stop.set()
        t.join(3)
        server.shutdown()
        server.server_close()
        conn.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root, patch.object(config,"find_config",return_value=None), \
            patch.object(dash, "services", return_value=[]), patch.object(github_app, "installation"), \
            patch.object(publish, "suggest", return_value=TARGET):
        main(Path(root))
