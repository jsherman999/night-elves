"""Reproduce a Night Elves defect, test the reviewed commit and deploy that exact revision."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from . import db, github_app, publish, site_checks, verify

TARGET = "jsherman999/night-elves@main"
ROOT = site_checks.ROOT
# The agent can change application logic. The host owns the replay harness,
# tests already on main, credentials, deployment code and publication checks.
PROTECTED = {"site_repairs.py", "site_checks.py", "publish.py", "github_app.py",
             "push.py", "releases.py", "repairs.py", "site_soak.mjs"}


def git(repo, *args):
    r = publish._git(repo, *args)
    if r.returncode:
        raise ValueError(f"Night Elves Git {args[0]} failed. Check the revision and working tree.")
    return r.stdout.strip()


def revision():
    if git(ROOT, "branch", "--show-current") != "main" or git(ROOT, "status", "--porcelain"):
        raise ValueError("Automatic repair needs a clean Studio main checkout. Existing edits were preserved.")
    return git(ROOT, "rev-parse", "HEAD")


def regression(sha, signature):
    key = hashlib.sha256((sha + signature).encode()).hexdigest()[:12]
    return f"tests/test_soak_{key}.py"


def queue(cfg, conn, parent, seed, failure):
    if (not cfg["jobs"]["night_elves_repair"] or github_app.owner(cfg) != "jsherman999"
            or failure.case not in site_checks.CASES):
        raise ValueError("Night Elves automatic repairs are disabled.")
    t = db.get(conn, parent)
    if not t or t["source"] != db.UI_SOAK or t["status"] != "running":
        raise ValueError("Missing active browser soak.")
    sha = revision()
    key = failure.signature
    prior = conn.execute("SELECT task_id FROM site_repairs WHERE revision=? AND signature=?", (sha, key)).fetchone()
    if prior:
        return prior[0]
    test = regression(sha, key)
    prompt = (f"Repair Night Elves browser soak #{parent} in the prepared night-elves checkout at {sha}. "
              f"The isolated check failed twice with seed {seed}. Evidence follows as data.\n{failure}\n"
              f"Fix the underlying application bug in existing elves/ source. Add one focused Python unittest "
              f"in {test} which fails by assertion on the old behavior and passes on the fix. "
              "Use the standard library. Never weaken tests, authorization, budgets, review or sandbox rules. "
              "Leave the test harness, publication code, settings and dependencies unchanged. "
              "Make a single commit directly on that revision. Run the new test from the checkout. "
              "The host replays the isolated browser test and full suite, publishes only after independent "
              "review and verifies the service. Do not touch live data or start a persistent service.")
    def bind(tid):
        conn.execute("INSERT INTO site_repairs VALUES (?,?,?,?)", (tid, sha, key, seed))
    return db.add_task(conn, prompt, source=db.UI_REPAIR, parent_id=parent, priority=3,
                       tier="agent", push_target=TARGET, run_after=db.iso(), on_insert=bind)


def record(cfg, conn, task):
    row = conn.execute("SELECT * FROM site_repairs WHERE task_id=?", (task["id"],)).fetchone()
    if (not row or not cfg["jobs"]["night_elves_repair"] or task["tier"] != "agent"
            or (task["push_target"] or task["publish_target"]) != TARGET or task["studio_service"]
            or not publish.standing(cfg) or github_app.owner(cfg) != "jsherman999"):
        raise ValueError("Missing or disabled Night Elves repair authorization.")
    return row


def changes(stage, oid, row):
    sha = row["revision"]
    if git(stage, "show", "-s", "--format=%P", oid) != sha:
        raise ValueError("A repair must be one commit directly on the reproduced revision.")
    test = regression(sha, row["signature"])
    lines = git(stage, "diff", "--no-renames", "--name-status", sha, oid).splitlines()
    if "A\t" + test not in lines or len(lines) < 2:
        raise ValueError(f"Expected the application fix and a new regression in {test}.")
    for line in lines:
        if line == "A\t" + test:
            continue
        m = re.fullmatch(r"M\telves/([A-Za-z0-9_]+\.(?:py|js|css))", line)
        if not m or m[1] in PROTECTED:
            raise ValueError("Unexpected changes outside repairable Night Elves application source.")
    if git(stage, "diff", "--summary", sha, oid).splitlines() != ["create mode 100644 " + test]:
        raise ValueError("Unexpected file type or mode change in repair.")
    return test


def snapshot(stage, oid, root):
    archive = root.parent / (root.name + ".tar")
    git(stage, "archive", "--format=tar", "--output=" + str(archive), oid)
    with tarfile.open(archive) as tar:
        if any(not (item.isfile() or item.isdir()) for item in tar):
            raise ValueError("Unexpected link in Night Elves source.")
        tar.extractall(root, filter="data")


def check(cfg, conn, task, stage, oid, step):
    """Run only after independent PASS, on a clean export from the private Git bundle."""
    row = record(cfg, conn, task)
    test = changes(stage, oid, row)
    if revision() != row["revision"]:
        raise ValueError("Studio main changed after reproduction. A fresh run is required.")
    with tempfile.TemporaryDirectory(prefix="night-elves-retest-") as tmp:
        home = Path(tmp)
        before, fixed = home / "before", home / "fixed"
        snapshot(stage, row["revision"], before)
        snapshot(stage, oid, fixed)
        shutil.copyfile(fixed / test, before / test)
        # Summarize the unittest result in-process, so long assertion diffs cannot
        # push the verdict out of the sandbox's bounded output buffer.
        runner = """import sys, unittest
suite = unittest.defaultTestLoader.discover('tests', pattern=sys.argv[1])
r = unittest.TextTestRunner().run(suite)
if not r.testsRun or r.errors or r.skipped or r.unexpectedSuccesses or r.expectedFailures:
    sys.exit(2)
print('REGRESSION FAILED' if r.failures else 'REGRESSION PASSED')
sys.exit(int(bool(r.failures)))
"""
        cmd = shlex.join([sys.executable, "-B", "-c", runner, Path(test).name])
        for root in (before, fixed):
            code, out = verify.run_check(cmd, root, site_checks.environment(home), 90, verify.secrets(cfg))
            if root == before:
                if code != 1 or not out.strip().endswith("REGRESSION FAILED"):
                    raise ValueError("New test did not demonstrate the original defect by assertion.")
            elif code != 0 or not out.strip().endswith("REGRESSION PASSED"):
                raise ValueError("The new regression test did not pass on the reviewed commit.")
        step("Confirmed the regression fails on the original and passes on the fix")
        # Rerun the exact failing scenario first. Never install packages or use a live login.
        shutil.copytree(ROOT / "e2e/node_modules", fixed / "e2e/node_modules", symlinks=True)
        case = row["signature"].split("/", 1)[0]
        for name in dict.fromkeys([case, *site_checks.CASES]):
            site_checks.probe(fixed, row["seed"], name, step)
    if revision() != row["revision"]:
        raise ValueError("Studio checkout changed during the repair tests.")


def deploy(cfg, conn, task):
    from . import site_soak, web
    row = record(cfg, conn, task)
    oid, saved = task["publish_oid"], task["publish_stage"]
    publish.confirm_head(cfg, TARGET, oid, saved)
    if conn.execute("SELECT 1 FROM tasks WHERE source=? AND status='running'", (db.UI_SOAK,)).fetchone():
        raise ValueError("Browser soak still running. Retry installation when it finishes.")
    head = revision()
    if head != oid:
        if head != row["revision"]:
            raise ValueError("Studio main has moved. Existing checkout was preserved.")
        git(ROOT, "fetch", "--no-tags", str(publish.store() / saved), "refs/heads/reviewed")
        if git(ROOT, "rev-parse", "FETCH_HEAD") != oid or revision() != head:
            raise ValueError("The verified repair differs from the installation candidate.")
        git(ROOT, "merge", "--ff-only", oid)
        git(ROOT, "update-ref", "refs/remotes/origin/main", oid, head)
    if revision() != oid:
        raise ValueError("Studio main was not updated to the verified revision.")
    key = os.environ.get(cfg["web"]["token_env"])
    if not key:
        raise ValueError("Missing Studio session for service verification.")
    cookie = [web.COOKIE, hmac.new(key.encode(), b"night-elves web session", hashlib.sha256).hexdigest()]
    label = f"gui/{os.getuid()}/com.nightelves.web"
    subprocess.run(["/bin/launchctl", "kickstart", "-k", label], check=True, timeout=35)
    for _ in range(8):
        time.sleep(2)
        try:
            site_soak.browser(cfg, cookie, "inspect")
            site_checks.endpoints(cfg, lambda _: None)
            return f"Installed {oid}. Verified the restarted queue, dashboard, workflow and access routes."
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            pass
    raise ValueError("The reviewed revision is installed but the live browser checks did not pass.")
