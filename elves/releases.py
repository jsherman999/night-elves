"""Host-only publication of tested Panzer War repairs, followed by a real Pages replay."""
from __future__ import annotations
import hashlib, json, re, shutil, subprocess, tempfile
from datetime import timedelta
from pathlib import Path

from . import artifacts, db, github_app, publish, repairs, soak

TARGET = "jsherman999/panzer-war@main"
URL = "https://github.com/jsherman999/panzer-war.git"
SITE = "https://jsherman999.github.io/panzer-war/"
REF = "refs/heads/main"
RETRIES = 5


class Stale(publish.PublishError):
    """A new revision requires a new test run and review."""


def get(conn, tid):
    return conn.execute("SELECT * FROM panzer_releases WHERE task_id=?", (tid,)).fetchone()


def _authorize(cfg):
    if not (cfg["jobs"]["panzer_repair"] and cfg["jobs"]["panzer_publish"]
            and cfg["push"]["github_app"] and publish.destination(cfg, TARGET) == ("panzer-war", "main")):
        raise publish.PublishError("Automatic Panzer War publication is disabled.")


def _token(cfg):
    _authorize(cfg)
    return github_app.token(cfg, "panzer-war", contents_only=True)


def _git(stage, *args, token=None):
    result = publish._git(stage, *args, token=token)
    if result.returncode:
        # Never return Git's output or environment to an agent or a task log.
        raise publish.PublishError("Git could not complete the Panzer War release operation.")
    return result.stdout.strip()


def freeze(cfg, row, tested, work):
    """Make one private commit from checked bytes. No workspace Git, hooks or agent refs."""
    base = row["revision"]
    if not publish.OID.fullmatch(base) or tested.get("revision") != base:
        raise publish.PublishError("Missing or mismatched tested revision.")
    with artifacts.open_file(work, repairs.PATCH) as (stream, info):
        if info.st_size > 16 * 2**20:
            raise publish.PublishError("Patch is too large for automatic publication.")
        patch = stream.read()
        if hashlib.sha256(patch).hexdigest() != tested["digest"]:
            raise publish.PublishError("Patch changed during review. A new check is required.")
    test = repairs.regression(base, row["signature"])
    edits = tested["edits"]
    if test not in edits or len(edits) < 2:
        raise publish.PublishError("Missing tested code or regression.")
    if [(s, n) for s, n, _ in tested["games"]] != [tuple(c) for c in json.loads(row["cases"])]:
        raise publish.PublishError("Replay evidence does not match the failing games.")
    token = _token(cfg)
    publish.store().mkdir(mode=0o700, parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="review-", dir=publish.store()))
    try:
        _git(stage, "init", "--bare", "-q", "--template=")
        _git(stage, "fetch", "--no-tags", "--depth=1", URL, REF, token=token)
        if _git(stage, "rev-parse", "FETCH_HEAD") != base:
            raise Stale("Panzer War main changed since the soak. New checks and review are required.")
        _git(stage, "read-tree", base)
        # Require the reviewed diff on the authenticated base and the exact tested
        # source bytes to produce the same Git tree, including file modes.
        with tempfile.NamedTemporaryFile(dir=stage) as f:
            f.write(patch)
            f.flush()
            _git(stage, "apply", "--cached", "--whitespace=nowarn", f.name)
        reviewed = _git(stage, "write-tree")
        _git(stage, "read-tree", base)
        for name, content in edits.items():
            if name != test and (not re.fullmatch(r"packages/(?:hex|pl)/src/[A-Za-z0-9_-]+\.ts", name)
                                 or not _git(stage, "ls-tree", base, "--", name).startswith("100644 blob ")):
                raise publish.PublishError("A proposed file is outside the approved game source.")
            if name == test and _git(stage, "ls-tree", base, "--", name):
                raise publish.PublishError("An existing test cannot be replaced.")
            with tempfile.NamedTemporaryFile(dir=stage) as f:
                f.write(content.encode())
                f.flush()
                blob = _git(stage, "hash-object", "-w", "--no-filters", f.name)
            _git(stage, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        tree = _git(stage, "write-tree")
        if tree != reviewed or set(_git(stage, "diff", "--name-only", base, tree).splitlines()) != set(edits):
            raise publish.PublishError("Commit does not contain exactly the tested files.")
        oid = _git(stage, "-c", "user.name=Night Elves", "-c", "user.email=night-elves@localhost",
                   "commit-tree", tree, "-p", base, "-m",
                   f"Fix Panzer War soak failure (Night Elves task {row['task_id']})")
        _git(stage, "update-ref", "refs/heads/reviewed", oid)
        return oid, stage.name
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def send(cfg, release, base):
    """Idempotent after a lost acknowledgement. Never merge, rebase or force push."""
    oid, saved = release["oid"], release["stage"]
    if not publish.OID.fullmatch(oid) or not publish.STAGE.fullmatch(saved):
        raise publish.PublishError("Invalid reviewed commit record.")
    stage = publish.store() / saved
    if (stage.is_symlink() or not stage.is_dir() or
            _git(stage, "rev-list", "--parents", "-1", "refs/heads/reviewed") != f"{oid} {base}"):
        raise publish.PublishError("The frozen commit or its parent changed.")
    token = _token(cfg)
    def head():
        return _git(stage, "ls-remote", "--refs", URL, REF, token=token).split("\t")[0]
    remote = head()
    if remote == oid:
        return
    if remote != base:
        raise Stale("Panzer War main moved. No push was attempted.")
    publish._git(stage, "push", "--porcelain", URL, f"{oid}:{REF}", token=token)
    if head() != oid:
        raise publish.PublishError("Could not verify the push to Panzer War main.")


def verify_site(cfg, oid, games):
    """Only the trusted browser probe runs on the host, without an inherited login."""
    tools = Path(cfg["paths"]["db"]).parent / "panzer-browser"
    selected = [games[0], games[-1]]
    with tempfile.TemporaryDirectory(prefix="panzer-browser-") as tmp:
        proc = subprocess.run(
            ["node", str(Path(__file__).with_name("panzer_live.mjs")), str(tools), oid, json.dumps(selected)],
            cwd=tmp, env={"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "HOME": tmp, "TMPDIR": tmp},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=175)
    if proc.returncode or json.loads(proc.stdout) != {"revision": oid, "games": selected}:
        raise publish.PublishError("Pages has not served the matching build and passed both browser games yet.")
    return " · ".join(f"{view} {sid} seed {seed} ({winner})"
                      for view, (sid, seed, winner) in zip(("Phone", "Desktop"), selected))


def _receipt(cfg, tid, note):
    path = Path(cfg["paths"]["results"]) / f"{tid}.md"
    try:
        with path.open("a") as f:
            f.write(f"\n## Panzer War release · {db.iso()}\n\n{note}\n")
    except OSError:
        pass  # The queue retains the release state independently of the report.


def start(cfg, conn, task, work, tested, executor, reviewer, now, stage):
    """Only called after the independent PASS. Save the frozen commit before any push."""
    tid = task["id"]
    try:
        _authorize(cfg)
        parent = db.get(conn, task["parent_id"])
        if (task["source"] != db.REPAIR or task["tier"] != "agent" or task["push_target"]
                or not parent or parent["tier"] != "job" or parent["source"] != soak.SOURCE
                or parent["status"] != "failed" or not reviewer or reviewer == executor):
            raise publish.PublishError("Automatic publication requires an independently reviewed soak repair.")
        row = repairs.record(conn, tid)
        stage(tid, "game_push", "Preparing the tested repair for GitHub")
        oid, saved = freeze(cfg, row, tested, work)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        note = str(exc) if isinstance(exc, publish.PublishError) else "Could not prepare the reviewed Panzer War commit."
        db.update(conn, tid, status="failed", last_error=note, pending_review=None)
        _receipt(cfg, tid, note)
        return "failed"
    with conn:
        conn.execute("INSERT INTO panzer_releases (task_id,oid,stage,reviewer,games,state) "
                     "VALUES(?,?,?,?,?,'ready')", (tid, oid, saved, reviewer, json.dumps(tested["games"])))
    return advance(cfg, conn, tid, now, stage)


def advance(cfg, conn, tid, now, stage):
    """A durable checkpoint separates the push and live verification. Reuse on restart."""
    release = get(conn, tid)
    oid, state = release["oid"], release["state"]
    attempts = release["attempts"]
    link = f"[{oid[:10]}](https://github.com/{soak.REPO}/commit/{oid})"
    try:
        _authorize(cfg)
        if state == "ready":
            stage(tid, "game_push", "Pushing the reviewed repair to Panzer War main")
            send(cfg, release, repairs.record(conn, tid)["revision"])
            state, attempts = "published", 0
            note = f"Pushed and verified {link} on main. Waiting for GitHub Pages."
            status = "queued"
        elif state == "published":
            stage(tid, "game_live", "Verifying the deployment and playing both browser games")
            outcome = verify_site(cfg, oid, json.loads(release["games"]))
            state, status = "verified", "done"
            note = f"[Live game]({SITE}) verified at {link}. {outcome}."
        elif state == "verified":
            db.update(conn, tid, status="done", last_error=None)
            return "done"
        else:
            raise Stale("Unknown release state. No push attempted.")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        attempts += 1
        reason = str(exc) if isinstance(exc, publish.PublishError) else "GitHub or the live check was unavailable."
        status = "failed" if isinstance(exc, Stale) or attempts >= RETRIES else "queued"
        note = ("Already pushed. " if state == "published" else "") + reason
        note += " Will retry automatically." if status == "queued" else " See the repair report."
    error = note if status == "failed" else None
    with conn:
        conn.execute("UPDATE panzer_releases SET state=?,attempts=?,note=? WHERE task_id=?",
                     (state, attempts, note, tid))
        conn.execute("UPDATE tasks SET status=?,run_after=?,last_error=?,pending_review=NULL,"
                     "feedback=NULL,updated_at=? WHERE id=?",
                     (status, db.iso(now() + timedelta(minutes=2)) if status == "queued" else None,
                      error, db.iso(), tid))
    _receipt(cfg, tid, note)
    if state == "verified":
        publish.discard(release["stage"])
    return "retried" if status == "queued" else status
