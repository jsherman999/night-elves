"""Scheduled Panzer War bot games. No agent, credentials or checkout required."""
from __future__ import annotations
import gzip, io, json, re, shlex, shutil, tarfile, tempfile, time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.request import urlopen
from . import db, verify

REPO = "jsherman999/panzer-war"
SOURCE = "panzer-war"
GAMES = 100
RUNNER = Path(__file__).with_name("panzer_soak.mjs")
MAX_BYTES = 8 * 1024 * 1024


def schedule(conn, cfg, now):
    """Keep the next 01:00 visible. A cancelled or finished slot stays consumed."""
    if not cfg["jobs"]["panzer_war"]:
        return
    today = now.astimezone().date()
    with conn:
        for day in (today, today + timedelta(days=1)):
            # Ask the host for the offset on *that* date, including DST transitions.
            due = datetime.combine(day, datetime.min.time()).replace(hour=1).astimezone()
            stamp = db.iso(now)
            conn.execute(
                "INSERT INTO tasks(created_at,updated_at,source,tier,prompt,run_after) "
                "SELECT ?,?,?,'job',?,? WHERE NOT EXISTS "
                "(SELECT 1 FROM tasks WHERE tier='job' AND source=? AND run_after=?)",
                (stamp, stamp, SOURCE, f"Panzer War · {GAMES} bot games · {day}", db.iso(due),
                 SOURCE, db.iso(due)))
            if due > now:
                break


def _source(root, cache):
    """Fetch public main. Only copy regular TypeScript files, never archive paths or links."""
    cached = False
    try:
        with urlopen(f"https://codeload.github.com/{REPO}/tar.gz/refs/heads/main", timeout=20) as r:
            data = r.read(MAX_BYTES + 1)
    except OSError:
        if not cache.is_file():
            raise
        data, cached = cache.read_bytes(), True
    if len(data) > MAX_BYTES:
        raise ValueError("Panzer War archive too large")
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
        raw = gz.read(4 * MAX_BYTES + 1)
    if len(raw) > 4 * MAX_BYTES:
        raise ValueError("Unpacked Panzer War archive too large")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        sha = archive.pax_headers.get("comment", "")
        if not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise ValueError("Missing GitHub revision")
        for item in archive:
            match = re.fullmatch(r"panzer-war-main/(packages/(?:hex|pl)/src/[\w.-]+\.ts)", item.name)
            if match and item.isfile() and not item.name.endswith(".test.ts"):
                path = root / match[1]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(archive.extractfile(item).read())
    for package in ("pl", "hex"):
        if not (root / "packages" / package / "src/index.ts").is_file():
            raise ValueError(f"Missing Panzer War {package} package")
    if not cached:
        with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as tmp:
            tmp.write(data)
        Path(tmp.name).replace(cache)
    return sha, cached


def _node(cfg, root, *args):
    cmd = shlex.join(["node", "--permission", "--allow-fs-read=.", "./panzer_soak.mjs", *args])
    env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "HOME": str(root)}
    code, output = verify.run_check(cmd, root, env, 10, [*verify.secrets(cfg), Path.home()])
    if code is None:
        raise RuntimeError("Game exceeded 10 seconds")
    if code:
        raise RuntimeError(f"Node exited {code}: {output[:450]}")
    return json.loads(output)


def run(cfg, day):
    with tempfile.TemporaryDirectory(prefix="panzer-") as work:
        root = Path(work)
        sha, cached = _source(root, Path(cfg["paths"]["db"]).with_name("panzer-war.tar.gz"))
        shutil.copyfile(RUNNER, root / RUNNER.name)
        ids = _node(cfg, root)
        if (not isinstance(ids, list) or not 1 <= len(ids) <= GAMES
                or not all(isinstance(s, str) and re.fullmatch(r"s[0-9]+", s) for s in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Invalid Panzer War scenario list")
        return _games(cfg, root, ids, day, sha, cached)


def _games(cfg, root, ids, day, sha, cached):
    first = (day - date(2025, 1, 1)).days * GAMES + 1
    counts, failures, moves = Counter(), [], 0
    table = ["| Scenario | Seeds | Allied | German | Draw | Failed |", "|---|---|---|---|---|---|"]
    deadline = time.monotonic() + 300
    for i, sid in enumerate(ids):
        n = GAMES // len(ids) + (i < GAMES % len(ids))
        scores = Counter()
        for seed in range(first, first + n):
            if time.monotonic() > deadline:
                raise RuntimeError(f"Soak exceeded five minutes at {sid} seed {seed}. "
                                   + (failures[0] if failures else ""))
            try:
                game = _node(cfg, root, sid, str(seed))
                if isinstance(game, dict) and "error" in game:
                    action = game.get("action") or {}
                    detail = (f"{game['error']} · {game.get('scenario', sid)} · "
                              f"turn {game.get('turn', '?')}, {game.get('side', '?')} "
                              f"{game.get('phase', '?')}, action {game.get('moves', '?')}")
                    if action:
                        detail += f" · `{json.dumps(action)}`"
                    raise ValueError(detail[:650])
                if not isinstance(game, dict) or game.get("winner") not in ("allied", "german", "draw"):
                    raise ValueError(json.dumps(game, ensure_ascii=False)[:650])
                if type(game.get("moves")) is not int or game["moves"] <= 0:
                    raise ValueError("Missing move count")
                scores[game["winner"]] += 1
                moves += game["moves"]
            except (ValueError, RuntimeError) as exc:
                scores["failed"] += 1
                failures.append(f"- `{sid} {seed}` · " + " ".join(str(exc).split()))
        counts.update(scores)
        table.append(f"| {sid} | {first}–{first+n-1} | {scores['allied']} | {scores['german']} "
                     f"| {scores['draw']} | {scores['failed']} |")
        first += n
    passed = GAMES - len(failures)
    summary = f"{passed}/{GAMES} passed · {moves:,} actions in completed games"
    body = [f"## Panzer War · {day}", "", f"**{summary}**", "",
            f"{counts['allied']} Allied wins · {counts['german']} German wins · {counts['draw']} draws",
            "", f"[{REPO} @ {sha[:10]}](https://github.com/{REPO}/commit/{sha})"
            + (" · **Offline, used cached source**" if cached else " · main"), ""]
    if failures:
        body.extend(["## Reproduce failures", "",
                     "From a Panzer War checkout at the linked revision, substitute a scenario "
                     "and seed from this list in the command below.", "", *failures, "",
                     f"`node --permission --allow-fs-read=. {shlex.quote(str(RUNNER))} SCENARIO SEED`", ""])
    body.extend(["## Results by scenario", "", *table, "",
                 "Each bot move is replayed and checked for legal actions, valid positions, "
                 "stacking, wrecks, transports and scores. Each phase must advance and match "
                 "the replay. Games must finish within their turn limit."])
    error = f"{len(failures)} games failed. {failures[0][2:145]}" if failures else None
    return "\n".join(body), error


def process(cfg, conn, task, log):
    tid = task["id"]
    if task["source"] != SOURCE or not cfg["jobs"]["panzer_war"]:
        return "skipped"
    if not db.claim(conn, tid, "running", task):
        return "skipped"
    start = time.monotonic()
    log(f"#{tid} starting Panzer War bot games")
    db.update(conn, tid, backend="panzer_soak")
    try:
        day = datetime.fromisoformat(task["run_after"]).astimezone().date()
        report, error = run(cfg, day)
    except Exception as exc:  # Isolate job failures from the rest of the queue.
        error = f"Soak interrupted. {type(exc).__name__} · {str(exc)[:600]}"
        report = "## Panzer War could not complete\n\n" + error
    path = Path(cfg["paths"]["results"]) / f"{tid}.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(report + "\n")
    except OSError as exc:
        error = f"Could not save the bot report. {exc}"
        path = None
    status = "failed" if error else "done"
    db.update(conn, tid, status=status, last_error=error, result_path=str(path) if path else None)
    db.add_secs(conn, tid, round(time.monotonic() - start, 1))
    log(f"#{tid} Panzer War · {error or 'all games passed'}")
    return status
