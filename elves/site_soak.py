"""An independent Studio controller for the nightly Night Elves browser test."""
from __future__ import annotations

import json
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
                            text=True, capture_output=True, timeout=90,
                            env={"PATH": studio.PATH, "HOME": str(Path.home())})
    if result.returncode:
        raise RuntimeError(f"Browser {operation} failed. " + live.redact(result.stderr.strip()[:450]))
    return json.loads(result.stdout)


def completed(conn, child, deadline):
    while time.monotonic() < deadline:
        t = db.get(conn, child)
        if t["status"] == "done":
            return t
        if t["status"] in ("cancelled", "failed"):
            raise RuntimeError(f"Child #{child} {t['status']}. {t['last_error'] or ''}")
        time.sleep(5)
    raise TimeoutError(f"Timed out watching #{child}. Check the queue, model availability and worker log.")


def exercise(cfg, conn, tid, cookie, step):
    """Never acquire the dispatcher lock. Only the worker may execute or publish child tasks."""
    validate(cfg)
    deadline = time.monotonic() + TIMEOUT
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
                        target=target if tier == "agent" else None)["id"]
        task = db.get(conn, child)
        if (not task or task["source"] != "web" or task["prompt"] != prompt
                or task["parent_id"] is not None or not task["run_after"]):
            raise ValueError("Browser submission did not match the immediate task.")
        db.update(conn, child, parent_id=tid)
        step(f"Monitoring {tier.title()} child #{child}")
        task = completed(conn, child, deadline)
        browser(cfg, cookie, "result", child=child)
        if tier == "auto":
            step(f"Checking Run again on #{child}")
            def executions():
                return conn.execute("SELECT count(*) FROM spend WHERE task_id=? AND role='execute'",
                                    (child,)).fetchone()[0]
            before = executions()
            browser(cfg, cookie, "retry", child=child)
            completed(conn, child, deadline)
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
        exercise(cfg, conn, tid, cookie, step)
    except Exception as exc:
        error = live.redact(str(exc))[:650] or type(exc).__name__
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
                    conn.execute("UPDATE tasks SET status='failed', stage=NULL, updated_at=?, last_error=? "
                                 "WHERE source=? AND status='running'",
                                 (db.iso(), "Browser soak interrupted. Check its children before retrying.", db.UI_SOAK))
                tick(cfg, conn, [name, session], datetime.now().astimezone())
        except Exception as exc:
            print(f"Night Elves browser soak failed ({type(exc).__name__})", flush=True)
        time.sleep(30)
