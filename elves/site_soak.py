"""An independent Studio controller for the nightly Night Elves browser test."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from . import db, github_app, live, publish, studio

RUNNER = Path(__file__).with_name("site_soak.mjs")
TIMEOUT = 3 * 3600


def validate(cfg):
    expected = github_app.owner(cfg) + "/night-elves-soak@main"
    if not publish.standing(cfg) or cfg["jobs"]["night_elves_soak"] != expected:
        raise ValueError(f"Night Elves soak requires the GitHub App, prompt targets and {expected}.")
    if cfg["web"]["host"] != "127.0.0.1":
        raise ValueError("The browser soak needs the Studio loopback web listener.")


def schedule(conn, cfg, now):
    """Reserve one slot per local date. Enabling in daytime starts tomorrow."""
    target = cfg["jobs"].get("night_elves_soak")
    if not target:
        return
    validate(cfg)
    local = now.astimezone()
    with conn:
        for day in (local.date(), local.date() + timedelta(days=1)):
            due = datetime.combine(day, datetime.min.time()).replace(hour=1).astimezone()
            if now - due > timedelta(hours=1):
                continue
            prompt = f"Night Elves · browser soak · {day} · {target}"
            conn.execute(
                "INSERT INTO tasks(created_at,updated_at,source,tier,prompt,run_after) "
                "SELECT ?,?,?,'job',?,? WHERE NOT EXISTS "
                "(SELECT 1 FROM tasks WHERE source=? AND run_after=?)",
                (db.iso(now), db.iso(now), db.UI_SOAK, prompt, db.iso(due), db.UI_SOAK, db.iso(due)))
            if due > now:
                break


def browser(cfg, cookie, operation, **args):
    # Browser gets only a loopback session via stdin. No API keys or Git credentials.
    request = dict(base=f"http://127.0.0.1:{cfg['web']['port']}", cookie=cookie,
                   operation=operation, **args)
    result = subprocess.run([studio.NODE, str(RUNNER)], input=json.dumps(request),
                            text=True, capture_output=True, timeout=150 if operation == "submit" else 90,
                            env={"PATH": studio.PATH, "HOME": str(Path.home())})
    if result.returncode:
        raise RuntimeError(f"Browser {operation} failed. " + live.redact(result.stderr.strip()[:450]))
    return json.loads(result.stdout)


def ticket(session, tid, text, tier):
    msg = json.dumps([tid, text, tier]).encode()
    return f"{tid}." + hmac.new(session.encode(), msg, hashlib.sha256).hexdigest()


def authenticate(conn, session, value, text, tier):
    tid = int(value.split(".", 1)[0])
    task = db.get(conn, tid)
    if not (task and task["source"] == db.UI_SOAK and task["status"] == "running"
            and hmac.compare_digest(value, ticket(session, tid, text, tier))):
        raise ValueError("Invalid or expired browser test.")
    return tid


def child_worker(cfg, conn, deadline):
    # One dispatcher scoped to this controller. No global queue drain, stale
    # recovery, launchd lock, or quota reset. The normal policy and ledger apply.
    from . import backends, dispatcher
    worker = dispatcher.Night(cfg, conn, backends.build(cfg))
    worker.deadline = deadline
    return worker.process


def completed(conn, child, deadline, run):
    while time.monotonic() < deadline:
        t = db.get(conn, child)
        if t["status"] == "done":
            return t
        if t["status"] in ("cancelled", "failed"):
            raise RuntimeError(f"Child #{child} {t['status']}. {t['last_error'] or ''}")
        if t["status"] == "queued" and t["run_after"] and t["run_after"] <= db.iso():
            if run(t) != "skipped":
                continue
            raise RuntimeError(f"No eligible worker for child #{child}. Check model availability and budget.")
        time.sleep(5)
    raise TimeoutError(f"Timed out watching #{child}. Check the queue, model availability and worker log.")


def check_answer(task):
    text = Path(task["result_path"]).read_text()
    body = re.search(r"(?m)^## Result \([^\n]*\)\n([\s\S]*?)(?=^## |\Z)", text)
    if not body or body[1].strip() != "42":
        raise ValueError(f"Auto #{task['id']} must return only 42.")


def exercise(cfg, conn, tid, cookie, step):
    """Use the dispatcher for the two bound children without holding the normal queue lock."""
    validate(cfg)
    deadline = time.monotonic() + TIMEOUT
    run = child_worker(cfg, conn, deadline)
    target = cfg["jobs"]["night_elves_soak"]
    repo = target.split("@")[0]
    step("Checking the App installation and dedicated repository")
    if publish.suggest(cfg, repo) != target:
        raise ValueError(f"Expected {target} as the default branch.")
    step("Opening the queue, dashboard and workflow at phone width")
    browser(cfg, cookie, "inspect")
    marker = f"Night Elves browser soak #{tid}"
    prompts = [
        ("auto", f"{marker}. What is 17 + 25? Reply only with the number."),
        ("agent", f"{marker}. In the prepared checkout write only soak.txt with the single line "
         f"'Night Elves browser soak {tid}'. Verify its contents with an offline check. "
         f"Commit the change. Push the result to {target} once the tests pass.")
    ]
    for tier, prompt in prompts:
        step(f"Submitting {tier.title()} with Run now")
        child = browser(cfg, cookie, "submit", tier=tier, prompt=prompt,
                        parent=ticket(cookie[1], tid, prompt, tier),
                        target=target if tier == "agent" else None)["id"]
        task = db.get(conn, child)
        if (not task or task["source"] != "web" or task["prompt"] != prompt
                or task["parent_id"] != tid or not task["run_after"]
                or task["push_target"] != (target if tier == "agent" else None)):
            raise ValueError("Browser submission did not match the immediate task.")
        step(f"Monitoring {tier.title()} child #{child}")
        task = completed(conn, child, deadline, run)
        browser(cfg, cookie, "result", child=child)
        if tier == "auto":
            check_answer(task)
            step(f"Checking Run again on #{child}")
            def executions():
                return conn.execute("SELECT count(*) FROM spend WHERE task_id=? AND role='execute'",
                                    (child,)).fetchone()[0]
            before = executions()
            browser(cfg, cookie, "retry", child=child)
            check_answer(completed(conn, child, deadline, run))
            if executions() <= before:
                raise ValueError(f"No fresh execution for #{child} after Run again.")
            step(f"Verified a second completed run of #{child}")
        else:
            if task["publish_target"] != target or task["publish_state"] != "verified" or not task["publish_oid"]:
                raise ValueError(f"Missing GitHub verification for #{child}.")
            step(f"Verified reviewed push by #{child} to {target} at {task['publish_oid']}")
    for name, profile in cfg.get("services", {}).items():
        for url, marker in zip(profile["checks"], profile["expect"]):
            if not studio._responds(url, marker):
                raise ValueError(f"{name} failed its Studio health check at {url}")
        step(f"Verified the configured Studio endpoints for {name}")


def stop_children(conn, tid):
    conn.execute("UPDATE tasks SET status='failed', stage=NULL, updated_at=?, "
                 "last_error='Browser test stopped. Inspect work before retrying.', "
                 "publish_state=CASE WHEN publish_state='sending' THEN 'failed' ELSE publish_state END "
                 "WHERE parent_id=? AND source='web' AND status IN ('queued','running','planning','review')",
                 (db.iso(), tid))


def tick(cfg, conn, cookie, now):
    schedule(conn, cfg, now)
    task = conn.execute("SELECT * FROM tasks WHERE source=? AND tier='job' AND status='queued' "
                        "AND run_after<=? ORDER BY run_after LIMIT 1", (db.UI_SOAK, db.iso(now))).fetchone()
    if not task or not db.claim(conn, task["id"], "running", task):
        return
    tid = task["id"]
    started = time.monotonic()
    notes = []
    def step(label):
        notes.append(f"- {datetime.now():%H:%M:%S} {label}")
        live.set_stage(cfg, conn, tid, "check", label, "browser")
    error = None
    try:
        if (now - datetime.fromisoformat(task["run_after"])).total_seconds() > TIMEOUT:
            raise ValueError("Missed this night's browser test window.")
        if cfg["jobs"]["night_elves_explore"]:
            from . import site_checks
            site_checks.exercise(cfg, conn, tid, step)
        with github_app.report_retries(step):
            exercise(cfg, conn, tid, cookie, step)
    except Exception as exc:
        error = live.redact(str(exc))[:650] or type(exc).__name__
        with conn:
            stop_children(conn, tid)
    outcome = "failed" if error else "done"
    file = Path(cfg["paths"]["results"]) / f"{tid}.md"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"# {task['prompt']}\n\n" + "\n".join(notes) + "\n\n" + (error or "PASS") + "\n")
    live.event(cfg, tid, error or "Browser soak passed")
    db.update(conn, tid, status=outcome, stage=None, backend="browser", result_path=str(file),
              last_error=error, secs=round(time.monotonic() - started, 1))


def monitor(cfg, name, session):
    """One controller per bound web service. Recover an interruption without duplicating a push."""
    while True:
        try:
            with closing(db.connect(cfg["paths"]["db"])) as conn:
                with conn:
                    for row in conn.execute("SELECT id FROM tasks WHERE source=? AND status='running'",
                                            (db.UI_SOAK,)).fetchall():
                        stop_children(conn, row["id"])
                    conn.execute("UPDATE tasks SET status='failed', stage=NULL, updated_at=?, last_error=? "
                                 "WHERE source=? AND status='running'",
                                 (db.iso(), "Browser soak interrupted. Check its children before retrying.", db.UI_SOAK))
                tick(cfg, conn, [name, session], datetime.now().astimezone())
        except Exception as exc:
            print(f"Night Elves browser soak failed ({type(exc).__name__})", flush=True)
        time.sleep(30)
