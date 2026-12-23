"""SQLite queue and spend ledger."""
from __future__ import annotations
import json, re, sqlite3
from datetime import datetime, timezone
from pathlib import Path
from . import push

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'cli',        -- cli | web | sms | ...
  prompt TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 5,       -- 1 = most important
  tier TEXT NOT NULL DEFAULT 'auto',         -- auto | local | frontier | agent
  status TEXT NOT NULL DEFAULT 'queued',     -- queued | planning | running | review | done | failed | cancelled
  parent_id INTEGER REFERENCES tasks(id),
  backend TEXT,                              -- backend that produced the result
  result_path TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  feedback TEXT,                             -- reviewer feedback carried into the next attempt
  last_error TEXT,
  run_after TEXT,                            -- UTC; not started before this time
  override_hours INTEGER NOT NULL DEFAULT 0,  -- one attempt, consumed on claim
  images TEXT,                               -- 0.4.0 only; moved to files
  files TEXT,                                -- JSON [{name, kind, size}] in attachments/<id>/
  criteria TEXT,                             -- "done when": what the result must satisfy
  push_target TEXT,                          -- explicit GitHub owner/repo@branch, agent only
  push_mode TEXT,                            -- standing, local, or NULL for legacy one-shot tasks
  studio_service TEXT,                       -- host profile, bound to approved repository
  publish_target TEXT,                       -- consumed destination of a reviewed commit
  publish_oid TEXT,
  publish_stage TEXT,                        -- private host snapshot name
  publish_state TEXT,                        -- sending, failed, retry, verified
  pending_review TEXT,                       -- checked agent reply awaiting a manager
  session TEXT,                              -- "<backend> <id>" of the agent session to resume
  needs TEXT,                                -- auto tier: agent | web | answer, decided once
  secs REAL,                                 -- wall-clock seconds spent on it, all attempts
  archived INTEGER NOT NULL DEFAULT 0,       -- 1 = off the recent list; the result is kept
  budget_from TEXT,                          -- UTC; spend before this (earlier runs of the task)
                                             -- doesn't count towards its per-task ceiling
  timeouts INTEGER NOT NULL DEFAULT 0,       -- agent runs stopped at the time limit, then continued
  stage TEXT                                 -- JSON: the workflow step a run has it at (live.py)
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, priority, id);
CREATE TABLE IF NOT EXISTS soak_repairs (
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
  revision TEXT NOT NULL,
  signature TEXT NOT NULL,
  day TEXT NOT NULL,
  cases TEXT NOT NULL,
  UNIQUE (revision, signature)
);
CREATE TABLE IF NOT EXISTS panzer_releases (
  task_id INTEGER PRIMARY KEY REFERENCES soak_repairs(task_id),
  oid TEXT NOT NULL,
  stage TEXT NOT NULL,
  reviewer TEXT NOT NULL,
  games TEXT NOT NULL,
  state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  note TEXT
);
CREATE TABLE IF NOT EXISTS site_repairs (
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
  revision TEXT NOT NULL,
  signature TEXT NOT NULL,
  seed INTEGER NOT NULL,
  UNIQUE (revision, signature)
);
CREATE TABLE IF NOT EXISTS phone_check (
  id INTEGER PRIMARY KEY CHECK (id=1),
  observed_at TEXT NOT NULL,
  outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS spend (
  ts TEXT NOT NULL,
  backend TEXT NOT NULL,
  task_id INTEGER,
  role TEXT,                                 -- plan | execute | review | login | recovery | handoff
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  usd REAL NOT NULL DEFAULT 0,               -- billed against the API credit
  est_usd REAL,                              -- the same work at API prices (NULL = usd)
  secs REAL                                  -- how long the call took
);
CREATE INDEX IF NOT EXISTS spend_ts ON spend(backend, ts);
CREATE INDEX IF NOT EXISTS spend_execute ON spend(backend, task_id) WHERE role='execute';
"""
TIERS = ("auto", "local", "frontier", "agent")  # 'job' is reserved for internal schedules
REPAIR = "panzer-repair"
UI_SOAK = "night-elves-soak"
UI_REPAIR = "night-elves-repair"
# The controller owns its web children while the browser test is in progress.
# Repairs and user-initiated reruns after the soak use the regular worker.
ORDINARY = """NOT (source='web' AND EXISTS (
    SELECT 1 FROM tasks AS parent WHERE parent.id=tasks.parent_id
    AND parent.source='night-elves-soak' AND parent.status='running'))"""
ACTIVE = ("planning", "running", "review")  # a run is working on it; hands off
EDITABLE = ("queued", "failed", "cancelled")

def iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    for col, kind in (("run_after", "TEXT"), ("images", "TEXT"), ("files", "TEXT"),
                      ("criteria", "TEXT"), ("session", "TEXT"),  # before 0.2/0.4/0.5/0.7
                      ("push_target", "TEXT"), ("push_mode", "TEXT"), ("pending_review", "TEXT"), ("studio_service", "TEXT"),
                      ("publish_target", "TEXT"), ("publish_oid", "TEXT"),
                      ("publish_stage", "TEXT"), ("publish_state", "TEXT"),
                      ("needs", "TEXT"), ("secs", "REAL"),
                      ("override_hours", "INTEGER NOT NULL DEFAULT 0"),
                      ("archived", "INTEGER NOT NULL DEFAULT 0"), ("budget_from", "TEXT"),
                      ("timeouts", "INTEGER NOT NULL DEFAULT 0"),  # agent time limits
                      ("stage", "TEXT")):  # 0.9: the step a run is at
        if col not in cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {kind}")
    scols = {r[1] for r in conn.execute("PRAGMA table_info(spend)")}
    for col in ("est_usd", "secs"):
        if col not in scols:
            conn.execute(f"ALTER TABLE spend ADD COLUMN {col} REAL")
    old = conn.execute("SELECT id, images FROM tasks WHERE images IS NOT NULL AND files IS NULL")
    for tid, images in old.fetchall():  # 0.4.0 kept a list of image names
        conn.execute("UPDATE tasks SET files=? WHERE id=?", (json.dumps(
            [{"name": n, "kind": "image", "size": None} for n in json.loads(images)]), tid))
    conn.commit()
    return conn

def add_task(conn, prompt: str, source="cli", priority=5, tier="auto", parent_id=None,
             run_after: str | None = None, files=(), on_insert=None, vision=False,
             criteria: str | None = None, push_target: str | None = None,
             override_hours: bool = False, studio_service=None, push_mode=None) -> int:
    """on_insert(id) runs before the commit (attachments use it to move their files into
    place), so other connections never see the task without them. If it raises, nothing is
    added."""
    prompt = prompt.strip()
    _check(prompt, priority, tier, list(files), vision)
    now = iso()
    if override_hours:
        if tier not in TIERS or source == REPAIR or run_after:
            raise ValueError("Run now cannot be combined with a scheduled time.")
        run_after = now
    try:
        cur = conn.execute(
            "INSERT INTO tasks (created_at, updated_at, source, prompt, priority, tier, parent_id,"
            " run_after, files, criteria, push_target, override_hours, studio_service, push_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, now, source, prompt, int(priority), tier, parent_id, run_after,
             json.dumps(list(files)) if files else None, (criteria or "").strip() or None,
             push.validate(push_target, tier), int(override_hours), studio_service, push_mode))
        if on_insert:
            on_insert(cur.lastrowid)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return cur.lastrowid

def update(conn, task_id: int, **fields) -> None:
    fields["updated_at"] = iso()
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*fields.values(), task_id))
    conn.commit()

def _check(prompt=None, priority=None, tier=None, files=(), vision=False):
    """vision: a local vision model is configured, so the local tier can take images."""
    if prompt is not None and not prompt.strip():
        raise ValueError("empty prompt")
    if priority is not None and not 1 <= int(priority) <= 9:
        raise ValueError("priority must be 1-9")
    if tier is not None and tier not in TIERS:
        raise ValueError(f"tier must be one of {TIERS}")
    if tier is not None and files:
        from .attachments import check_tier
        check_tier(tier, list(files), vision)

def can_override(task) -> bool:
    """A manual Run now overrides the next attempt, never a recurring job."""
    return task["status"] == "queued" and task["tier"] in TIERS

def request_override(conn, task_id: int) -> None:
    """Apply only to the queued task checked under this write lock."""
    with conn:
        if not conn.in_transaction:  # LAN requests already hold the lock
            conn.execute("BEGIN IMMEDIATE")
        task = get(conn, task_id)
        if task is None:
            raise LookupError(f"no task #{task_id}")
        if task["status"] != "queued":
            raise ValueError(f"#{task_id} is {task['status']}, so it can't be changed now")
        if not can_override(task):
            raise ValueError("Only a queued task can run now.")
        now = iso()
        conn.execute("UPDATE tasks SET override_hours=1, run_after=?, updated_at=? WHERE id=?",
                     (now, now, task_id))

def change(conn, task_id: int, allowed=EDITABLE, vision=False, **fields) -> None:
    """Edit, cancel or requeue a task, but only while it is in one of the allowed states, so a
    task a run has already started is never changed underneath it. Raises LookupError or
    ValueError with a message fit to show the user."""
    t = get(conn, task_id)
    if t is None:
        raise LookupError(f"no task #{task_id}")
    if t["tier"] == "job" and fields != {"status": "cancelled"}:
        raise ValueError("Scheduled jobs can only be cancelled or archived.")
    if t["source"] == UI_REPAIR and fields != {"status": "cancelled"}:
        raise ValueError("Night Elves repairs use the recorded failure and a fixed destination.")
    if t["source"] == REPAIR and (fields.get("push_target") or
            {"prompt", "criteria", "tier"} & fields.keys()):
        raise ValueError("Soak repairs have fixed instructions and a host-controlled publication policy.")
    _check(fields.get("prompt"), fields.get("priority"), fields.get("tier"),
           json.loads(t["files"] or "[]"), vision)
    if "prompt" in fields:
        fields["prompt"] = fields["prompt"].strip()
    if "priority" in fields:
        fields["priority"] = int(fields["priority"])
    if "criteria" in fields:
        fields["criteria"] = (fields["criteria"] or "").strip() or None
    if (t["push_mode"] == "standing" and "push_target" not in fields
            and {"prompt", "tier", "criteria"} & fields.keys()):
        fields["push_target"] = t["push_target"] or t["publish_target"]
        if fields.get("prompt", t["prompt"]) == t["prompt"]:
            fields.setdefault("studio_service", t["studio_service"])
    if {"prompt", "tier", "criteria", "push_target"} & fields.keys():
        fields["pending_review"] = None
        fields.setdefault("studio_service", None)
        fields.update(publish_target=None, publish_oid=None, publish_stage=None, publish_state=None)
    if "push_target" in fields:
        fields["push_target"] = push.validate(fields["push_target"], fields.get("tier", t["tier"]))
        if not fields["push_target"] and t["push_mode"] == "standing":
            fields.setdefault("push_mode", "local")
    elif {"prompt", "criteria", "tier"} & fields.keys():
        fields["push_target"] = None
    if "prompt" in fields or "tier" in fields:
        # Preserve Auto origin on a promoted agent when saving the edit form.
        if fields.get("tier", t["tier"]) != "agent" or t["tier"] != "agent":
            fields["needs"] = None
    override = fields.get("override_hours", False)
    if override and not (fields.get("push_target") and fields.get("status") == "queued"
                         and not fields.get("run_after") and t["source"] != REPAIR):
        raise ValueError("Immediate publication needs a new push authorization and no scheduled time.")
    if override:
        fields["run_after"] = iso()
    fields["override_hours"] = int(override)
    fields["updated_at"] = iso()
    sets = ", ".join(f"{k}=?" for k in fields)
    marks = ",".join("?" * len(allowed))
    cur = conn.execute(f"UPDATE tasks SET {sets} WHERE id=? AND status IN ({marks})",
                       (*fields.values(), task_id, *allowed))
    conn.commit()
    if not cur.rowcount:
        status = get(conn, task_id)["status"]
        verb = "running" if status in ACTIVE else status
        raise ValueError(f"#{task_id} is {verb}, so it can't be changed now")
    if t["publish_stage"] and "publish_stage" in fields:
        from . import publish
        publish.discard(t["publish_stage"])

def cancel(conn, task_id: int) -> None:
    change(conn, task_id, ("queued", "failed"), status="cancelled")

def requeue(conn, task_id: int, **fields) -> None:
    """Back into the queue with fresh attempts: for failed, cancelled or finished tasks."""
    t = get(conn, task_id)
    if t and t["push_mode"] == "standing" and "push_target" not in fields:
        fields.update(push_target=t["push_target"] or t["publish_target"], studio_service=t["studio_service"])
    fields.setdefault("push_target", None)
    change(conn, task_id, ("failed", "cancelled", "done"), status="queued", attempts=0, timeouts=0,
           last_error=None, feedback=None, archived=0, budget_from=iso(), **fields)

def retry_publish(conn, task_id, target, oid):
    """An explicit reauthorization of one already reviewed snapshot, never a new coding turn."""
    cur = conn.execute(
        "UPDATE tasks SET status='queued', publish_state=CASE WHEN publish_state='service_failed' "
        "THEN 'service_retry' ELSE 'retry' END, updated_at=?, run_after=?, "
        "last_error=NULL, archived=0 WHERE id=? AND status='failed' AND publish_state IN ('failed','service_failed') "
        "AND publish_target=? AND publish_oid=? AND publish_stage IS NOT NULL AND push_target IS NULL",
        (iso(), iso(), task_id, target, oid))
    conn.commit()
    if cur.rowcount != 1:
        raise ValueError("This publication changed. Refresh the task before retrying.")

def archive(conn, task_id: int, on: bool = True) -> None:
    """Take a finished, failed or cancelled task off the recent list (or put it back). Its row,
    result file and workspace stay, so it can still be searched for and referenced."""
    t = get(conn, task_id)
    if t is None:
        raise LookupError(f"no task #{task_id}")
    if on and t["status"] not in ("done", "failed", "cancelled"):
        raise ValueError(f"#{task_id} hasn't finished, so it can't be archived")
    conn.execute("UPDATE tasks SET archived=? WHERE id=?", (int(on), task_id))  # not updated_at:
    conn.commit()                                                 # that is when it finished

MAX_SEARCH = 2 * 2**20  # bytes of each result file that a search reads

def search(conn, query: str, results: str | Path | None = None, limit: int = 50) -> list:
    """Tasks whose prompt or result contains every word of the query, any case, newest first,
    archived ones included. Returns [(task, snippet)]: the snippet is the result text around
    the first word found there, or "" when only the prompt matched. With `results`, only
    result files inside that folder are read."""
    words = query.lower().split()
    if not words:
        return []
    root = Path(results).expanduser().resolve() if results else None
    out = []
    for t in conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall():
        body = ""
        if t["result_path"]:
            p = Path(t["result_path"]).resolve()
            if (root is None or p.is_relative_to(root)) and p.is_file():
                with open(p, errors="replace") as f:
                    body = f.read(MAX_SEARCH)
        hay = (t["prompt"] + "\n" + body).lower()
        if not all(w in hay for w in words):
            continue
        hits = [m for w in words if (m := re.search(re.escape(w), body, re.I))]
        snippet = ""
        if hits:
            m = min(hits, key=lambda m: m.start())
            a, b = max(0, m.start() - 60), min(len(body), m.end() + 100)
            snippet = (("…" if a else "") + " ".join(body[a:b].split())
                       + ("…" if b < len(body) else ""))
        out.append((t, snippet))
        if len(out) >= limit:
            break
    return out

def classify(conn, task, needs: str) -> bool:
    """An editor can cancel, reschedule or rewrite an auto task while the model runs."""
    tier = "agent" if needs == "agent" else "auto"
    cur = conn.execute(
        "UPDATE tasks SET needs=?, tier=?, updated_at=? WHERE id=? AND status='queued' "
        "AND tier='auto' AND needs IS NULL AND prompt=? AND criteria IS ? "
        "AND priority=? AND run_after IS ? AND override_hours=?",
        (needs, tier, iso(), task["id"], task["prompt"], task["criteria"],
         task["priority"], task["run_after"], task["override_hours"]))
    conn.commit()
    return cur.rowcount == 1

def claim(conn, task_id: int, status: str, expected=None) -> bool:
    """Start work on a task, unless it was cancelled or edited away since it was picked."""
    guard, values = "", []
    if expected is not None:
        for col in ("prompt", "criteria", "tier", "priority", "run_after", "override_hours", "push_target", "push_mode",
                    "publish_state", "publish_target", "publish_oid", "studio_service"):
            guard += f" AND {col} IS ?"
            values.append(expected[col])
    # Keep the selected row for the attempt's review. Retries read the cleared flag.
    cur = conn.execute("UPDATE tasks SET status=?, override_hours=0, updated_at=? "
                       "WHERE id=? AND status='queued'" + guard,
                       (status, iso(), task_id, *values))
    conn.commit()
    return cur.rowcount == 1

def get(conn, task_id: int):
    return conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

def next_task(conn, skip=(), now: str | None = None, due_only=False):
    """Scheduled tasks that are due come first. due_only leaves out unscheduled tasks."""
    marks = ",".join("?" * len(skip))
    where = f"AND id NOT IN ({marks})" if skip else ""
    if due_only:
        where += " AND run_after IS NOT NULL"
    return conn.execute(
        f"SELECT * FROM tasks WHERE status='queued' AND source<>? AND {ORDINARY} "
        f"AND (run_after IS NULL OR run_after<=?) {where}"
        " ORDER BY override_hours DESC, run_after IS NULL, priority, id LIMIT 1",
        (UI_SOAK, now or iso(), *skip)).fetchone()

def list_tasks(conn, status=None, limit=50, archived=None):
    """archived: True for only archived tasks, False for only the others, None for both."""
    if archived is not None:
        return conn.execute("SELECT * FROM tasks WHERE archived=? ORDER BY id DESC LIMIT ?",
                            (int(archived), limit)).fetchall()
    if status:
        return conn.execute("SELECT * FROM tasks WHERE status=? ORDER BY id DESC LIMIT ?",
                            (status, limit)).fetchall()
    return conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

def requeue_stale(conn) -> int:
    """Tasks left mid-flight by a crashed run go back to the queue."""
    conn.execute("UPDATE tasks SET status='failed', publish_state='service_failed', updated_at=?, "
                 "last_error='GitHub verified. Studio installation was interrupted. Retry the service.' "
                 f"WHERE publish_state='installing' AND {ORDINARY}", (iso(),))
    conn.execute("UPDATE tasks SET status='failed', publish_state='failed', updated_at=?, "
                 "last_error='Publishing was interrupted. Retry the reviewed commit to verify GitHub.' "
                 f"WHERE publish_state='sending' AND {ORDINARY}", (iso(),))
    conn.execute(f"UPDATE tasks SET stage=NULL WHERE {ORDINARY} AND stage IS NOT NULL AND status NOT IN "
                 "('planning','running','review')")
    cur = conn.execute("UPDATE tasks SET status='queued', updated_at=?, stage=NULL "
                       f"WHERE status IN ('planning','running','review') AND source<>? AND {ORDINARY}", (iso(), UI_SOAK))
    conn.commit()
    return cur.rowcount

def record_spend(conn, backend, task_id, role, tokens_in=0, tokens_out=0, usd=0.0, ts=None,
                 est_usd=None, secs=None):
    conn.execute("INSERT INTO spend (ts, backend, task_id, role, tokens_in, tokens_out, usd,"
                 " est_usd, secs) VALUES (?,?,?,?,?,?,?,?,?)",
                 (ts or iso(), backend, task_id, role, tokens_in, tokens_out, usd, est_usd, secs))
    conn.commit()

def add_secs(conn, task_id: int, secs: float) -> None:
    conn.execute("UPDATE tasks SET secs=COALESCE(secs,0)+? WHERE id=?", (secs, task_id))
    conn.commit()

def usage(conn, task_ids) -> dict:
    """Per task: {"in", "out", "usd" (billed), "est" (at API prices), "calls", "by": {backend:
    {"in", "out", "est"}}}, from the spend ledger."""
    ids = list(task_ids)
    out: dict = {}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    for r in conn.execute(
            "SELECT task_id, backend, SUM(tokens_in), SUM(tokens_out), SUM(usd), "
            f"SUM(COALESCE(est_usd, usd)), COUNT(*) FROM spend WHERE task_id IN ({marks}) "
            "GROUP BY task_id, backend ORDER BY MIN(ts)", ids):
        u = out.setdefault(r[0], {"in": 0, "out": 0, "usd": 0.0, "est": 0.0, "calls": 0, "by": {}})
        u["in"] += r[2] or 0
        u["out"] += r[3] or 0
        u["usd"] += r[4] or 0.0
        u["est"] += r[5] or 0.0
        u["calls"] += r[6]
        u["by"][r[1]] = {"in": r[2] or 0, "out": r[3] or 0, "est": r[5] or 0.0}
    return out

def task_usd(conn, task_id: int) -> float:
    """API credit billed to this task since it was last put (back) in the queue."""
    return conn.execute(
        "SELECT COALESCE(SUM(s.usd),0) FROM spend s JOIN tasks t ON t.id=s.task_id "
        "WHERE s.task_id=? AND (t.budget_from IS NULL OR s.ts>=t.budget_from)",
        (task_id,)).fetchone()[0]

def usd_since(conn, backend: str, since: str) -> float:
    return conn.execute("SELECT COALESCE(SUM(usd),0) FROM spend WHERE backend=? AND ts>=?",
                        (backend, since)).fetchone()[0]

def trial_available(conn, backend: str, limit: int | None, task_id: int) -> bool:
    """One first attempt per task, optionally limited to a pilot of N distinct tasks."""
    if limit is None:
        return not conn.execute("SELECT 1 FROM spend WHERE task_id=? AND backend=? "
                                "AND role='execute' LIMIT 1", (task_id, backend)).fetchone()
    used, seen = conn.execute(
        "SELECT count(DISTINCT task_id), count(CASE WHEN task_id=? THEN 1 END) "
        "FROM spend WHERE backend=? AND role='execute'", (task_id, backend)).fetchone()
    return not seen and used < limit

def runs_since(conn, backend: str, since: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM spend WHERE backend=? AND ts>=? AND role IS NOT 'login'",
                        (backend, since)).fetchone()[0]

def login_failures(conn, since: str) -> set[str]:
    """Keep the minute timer from retrying a bad login on every waiting task."""
    return {r[0] for r in conn.execute("SELECT DISTINCT backend FROM spend WHERE role='login' "
                                       "AND ts>=?", (since,))}

def recovered_since(conn, tid: int, since: str) -> bool:
    return conn.execute("SELECT 1 FROM spend WHERE task_id=? AND role='recovery' AND ts>=? LIMIT 1",
                        (tid, since)).fetchone() is not None
