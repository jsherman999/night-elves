"""Decide which backend plans, executes, and reviews each task.

The monthly API credit expires unused, so the policy is: stay local early in the
cycle, then spend what is left at an even pace, and in the last days let the
frontier model do the hard tasks outright.
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from datetime import date, datetime
from . import attachments, config, db, verify

MIN_USD = 0.05  # below this, treat tonight's API allowance as used up

@dataclass
class State:
    mode: str            # conserve | pace | endgame
    cycle_start: str     # UTC ISO timestamp
    days_left: int
    elapsed: float       # share of the cycle that has passed, 0..1
    credit: float
    spent: float
    tonight_allowance: float
    tonight_spent: float

    @property
    def remaining(self) -> float:
        return max(self.credit - self.spent, 0.0)

    @property
    def tonight_left(self) -> float:
        return max(min(self.tonight_allowance - self.tonight_spent, self.remaining), 0.0)

@dataclass
class Route:
    planner: str | None
    executor: str
    reviewer: str | None
    recovery: bool = False

def cycle_bounds(today: date, cycle_day: int) -> tuple[date, date]:
    y, m = today.year, today.month
    if today.day < cycle_day:
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    start = date(y, m, cycle_day)
    ny, nm = (y, m + 1) if m < 12 else (y + 1, 1)
    return start, date(ny, nm, cycle_day)

def snapshot(cfg: dict, conn, now: datetime, run_start: str) -> State:
    b = cfg["budget"]
    api = cfg["roles"]["frontier_api"]
    start, end = cycle_bounds(now.date(), b["cycle_day"])
    start_iso = db.iso(datetime(start.year, start.month, start.day, tzinfo=now.tzinfo))
    days_left = max((end - now.date()).days, 1)
    elapsed = (now.date() - start).days / (end - start).days
    spent = db.usd_since(conn, api, start_iso)
    remaining = max(b["monthly_credit_usd"] - spent, 0.0)
    if elapsed < b["start_fraction"]:
        mode, allowance = "conserve", b["conserve_night_cap_usd"]
    else:
        mode = "endgame" if days_left <= b["endgame_days"] else "pace"
        allowance = min(remaining / days_left * b["burst"], b["per_night_cap_usd"])
    return State(mode, start_iso, days_left, elapsed, b["monthly_credit_usd"], spent,
                 allowance, db.usd_since(conn, api, run_start))

def in_window(window, hour: int) -> bool:
    if not window:
        return True
    a, z = window
    return a <= hour < z if a <= z else (hour >= a or hour < z)

def names(cfg: dict, role: str) -> list[str]:
    """The backends named for a role, in order of preference: a role is a name or, for the
    roles in config.ROLE_LISTS, a list of them, and the first one that can run now does the job."""
    v = cfg["roles"].get(role) or []
    return [v] if isinstance(v, str) else [n for n in v if n]

def command_limit(c: dict) -> int | None:
    """Daily run quota. Keep the default for commands without an explicit setting."""
    limit = c.get("max_runs_per_night", 5)
    return None if limit == "unlimited" else limit

def available(name, cfg, conn, state: State | None, run_start: str, now: datetime, down=(),
              *, override_hours=False) -> bool:
    c = cfg["backends"].get(name)
    if not c or not c.get("enabled", True) or name in down:
        return False
    if c["type"] == "anthropic_api":
        return state is not None and state.tonight_left > MIN_USD
    if c["type"] == "command":
        limit = command_limit(c)
        return ((override_hours or in_window(c.get("window"), now.hour))
                and (limit is None or db.runs_since(conn, name, run_start) < limit))
    return True

def local_search(cfg: dict, name: str | None) -> bool:
    """Whether this backend is a local model set up to search the web (see webtools)."""
    c = cfg["backends"].get(name or "", {})
    return c.get("type") == "openai_compat" and bool(c.get("search_url"))

EXACT_PDF = re.compile(
    r"\b(?:json|csv|tsv|verbatim|transcrib\w*|ocr|exact(?:ly)?|extract\w*|"
    r"leading zeros?|machine.readable|fields?|serial numbers?|invoice numbers?|"
    r"(?:integer|number|digits) only|only (?:an? )?(?:integer|number))\b", re.I)

def request_text(task) -> str:
    return "\n".join(task[k] or "" for k in ("prompt", "criteria") if k in task.keys())

def prose_fallback(task, roles, ok):
    name = roles.get("local_fallback")
    if (name and name != roles["local"] and ok(name)
            and not verify.JSON_REQUEST.search(request_text(task))):
        return name
    return None

def vision_route(task, roles, kinds, ok):
    normal, backup = roles.get("local_vision"), roles.get("vision_fallback")
    precise = roles.get("precision_vision")
    if precise and "pdf" in kinds and EXACT_PDF.search(request_text(task)):
        choices = (precise, normal, backup)
    else:
        choices = (normal, backup)
    # On retry prefer a different model, including for exact extraction.
    if task["attempts"]:
        previous = (task["backend"] if "backend" in task.keys() else None) or choices[0]
        choices = sorted(choices, key=lambda name: name == previous)
    return next((n for n in choices if n and ok(n)), None)

def route(task, cfg: dict, state: State, ok, trial=None) -> Route | None:
    """ok(name) says whether a backend can be used right now. None = leave queued."""
    if task["tier"] == "agent":
        return agent_route(task, cfg, ok, trial)
    r, lim = cfg["roles"], cfg["limits"]
    local = r["local"] if ok(r["local"]) else None
    frontiers = [r["frontier_api"], *names(cfg, "frontier_sub")]
    frontier = next((n for n in frontiers if n and ok(n)), None)
    second = next((n for n in names(cfg, "second_opinion") + names(cfg, "stand_in") if ok(n)), None)

    fs = attachments.files(task)
    kinds = {f["kind"] for f in fs}
    needs = task["needs"] if "needs" in task.keys() else None
    if task["tier"] == "auto" and needs == "web" and "data" not in kinds:
        # Claude searches best (claude_api with server_tools). When it isn't available now, a
        # local model that can search takes the task, below; one that can't would answer from
        # memory, so the task waits for Claude instead, unless no Claude backend is set up.
        if frontier:
            return Route(None, frontier, None)
        if not (local and local_search(cfg, local)) and any(
                cfg["backends"].get(n, {}).get("enabled", True) and n in cfg["backends"]
                for n in frontiers):
            return None
    if "data" in kinds:  # only the agent can work on these; intake already insists on it
        return None
    if kinds & attachments.VISUAL:  # images or PDFs: Claude, or a local vision model
        vision = vision_route(task, r, kinds, ok) if attachments.local_can_see(fs) else None
        if task["tier"] == "local":
            return Route(None, vision, None) if vision else None
        if task["tier"] == "frontier" or not vision:
            return Route(None, frontier, None) if frontier else None
        if task["attempts"] >= lim["escalate_after"] and frontier:
            return Route(None, frontier, None)
        if state.mode == "endgame" and frontier and task["priority"] <= lim["hard_priority"]:
            return Route(None, frontier, None)
        return Route(None, vision, None)  # no planner or reviewer: they couldn't see the images
    if not local and needs != "web" and (needs == "answer" or not local_search(cfg, r["local"])):
        local = prose_fallback(task, r, ok)
    if task["tier"] == "local":
        return Route(None, local, None) if local else None
    if task["tier"] == "frontier":
        return Route(None, frontier, None) if frontier else None
    if task["attempts"] >= lim["escalate_after"] and frontier:
        return Route(None, frontier, None)  # local kept failing: escalate
    if state.mode == "endgame" and frontier and task["priority"] <= lim["hard_priority"]:
        return Route(None, frontier, None)
    if not local:
        return Route(None, frontier, None) if frontier else None
    rev = r.get("local_review") or local  # so local answers are checked in conserve mode too
    rev = rev if ok(rev) else local
    if state.mode == "conserve":
        return Route(None, local, second or rev)
    return Route(frontier, local, frontier or second or rev)

AGENT_TRIALS = ("small_agent_trial", "local_agent_trial")

def is_trial_agent(cfg, name):
    return bool(name) and any(name == cfg["roles"].get(role) for role in AGENT_TRIALS)

def is_local_agent(cfg, name):
    return bool(name) and (name == cfg["roles"].get("local_agent") or is_trial_agent(cfg, name))

CODE_TASK = re.compile(
    r"\b(?:code|coding|codebase|script|program|package|app|software|command.line|cli|api|"
    r"repository|repo|github|bug|debug|unit tests?|test suite|refactor|python\d*|javascript|"
    r"typescript|rust|swift|website|web app|html|css|sql|implement|feature|function|pytest)\b|"
    r"\.(?:py|js|ts|jsx|tsx|sh|go|rs|java|swift|cpp|rb|c|h)\b", re.I)
PRECISION_TASK = re.compile(
    r"\b(?:audits?|auditing|parse[sd]?|parsers?|parsing|regex\w*|regular expressions?|reconcil\w*|"
    r"rejected|reviewer feedback|strict validation|data integrity)\b", re.I)
SMALL_EDIT = re.compile(
    r"\b(?:typo[s]?|one[- ]line|single[- ]line|small (?:edit|fix|change|patch)|"
    r"minor (?:edit|fix|change)|rename (?:a |the )?(?:variable|label|parameter))\b", re.I)
TEST_SIGNAL = re.compile(
    r"\b(?:pytest|unittest|(?:npm|yarn|pnpm|swift|cargo|go) test|make (?:test|check)|"
    r"existing (?:unit |regression )?tests?|test suite|check\.sh)\b", re.I)
RISKY_EDIT = re.compile(
    r"\b(?:auth\w*|security|permissions?|payments?|credentials?|migrat\w*|database|"
    r"deploy\w*|production|refactor\w*|delete|push|no (?:existing )?tests?|"
    r"skip (?:the )?tests?|(?:do not|don't) run)\b", re.I)

def coding_trials(task, cfg, tried):
    """Ordered choices for a local job. Failed checks and rejected work go to the baseline."""
    if (task["push_target"] or task["feedback"] or task["priority"] <= cfg["limits"]["hard_priority"]
            or not CODE_TASK.search(task["prompt"])):
        return ()
    text = request_text(task)
    if PRECISION_TASK.search(text):
        return ()
    if tried or task["session"]:
        # A failed start or timeout from the small worker can use the routine pilot once.
        small = cfg["roles"].get("small_agent_trial")
        return ("local_agent_trial",) if tried == 1 and small and task["backend"] == small else ()
    if (SMALL_EDIT.search(task["prompt"]) and TEST_SIGNAL.search(text)
            and not RISKY_EDIT.search(text) and not attachments.files(task)):
        return AGENT_TRIALS
    return ("local_agent_trial",)

def agent_route(task, cfg: dict, ok, trial=None) -> Route | None:
    """The local agent (when roles.local_agent names one) goes first, like the local model for
    text; a frontier agent (roles.agent: Claude's, or the first in the list that can run now)
    takes over after escalate_after runs that failed or ran out of time, and takes hard tasks
    (priority <= hard_priority) from the start. Without a frontier agent, the local one keeps
    them."""
    r, lim = cfg["roles"], cfg["limits"]
    tried = task["attempts"] + ((task["timeouts"] or 0) if "timeouts" in task.keys() else 0)
    la = r.get("local_agent")
    strong = [n for n in names(cfg, "agent")
              if n in cfg["backends"] and cfg["backends"][n].get("enabled", True)]
    if la and (not strong or (tried < lim["escalate_after"]
                              and task["priority"] > lim["hard_priority"])):
        if trial:
            for role in coding_trials(task, cfg, tried):
                if worker := trial(task, role):
                    return Route(None, worker, None)
        if ok(la):
            return Route(None, la, None)
    first = next((n for n in strong if ok(n)), None)
    return Route(None, first, None) if first else None
