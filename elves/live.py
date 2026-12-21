"""Where a running task is now, and what its session has said so far.

The dispatcher names the step a task is at (`stage`) as it goes: the step is one of the boxes of
the workflow figures (workflow.py), so a task's page can draw the figure with that box lit. It
also keeps a session log beside the task's workspace, work/<id>.session.log, out of the agent's
reach: a line for each step and model call, what each call said back, and, for an agent that
runs as a command, its output as it arrives. The task's page reads the log a piece at a time
(/t/<id>/live), so it can be followed while the run goes on."""
from __future__ import annotations
import json, os, re
from datetime import datetime
from pathlib import Path

# The steps a task can be at, by the box of the workflow figure that stands for each: the
# figure's id, and what a step there is, for the page.
NODES = {
    "pickup": ("wf1", "A run has picked it up"),
    "classify": ("wf1", "Being sized up"),
    "frontier": ("wf2", "Claude is answering"),
    "vision": ("wf2", "Reading the attached images or PDFs"),
    "local_answer": ("wf2", "The local model is answering"),
    "review": ("wf2", "A reviewer is checking the answer"),
    "escalate": ("wf2", "Claude has taken the task over"),
    "answer_done": ("wf2", "Done"),
    "answer_failed": ("wf2", "Failed"),
    "agent_claude": ("wf3", "Claude's agent is working on it"),
    "agent_local": ("wf3", "The local agent is working on it"),
    "handoff": ("wf3", "Reading the last run to leave a handoff note"),
    "crashed": ("wf3", "The run crashed or the backend is down"),
    "check": ("wf3", "night-elves is running the agent's CHECK command"),
    "agent_review": ("wf3", "A second model is reading the workspace"),
    "retry": ("wf3", "A failed attempt: the reason goes back to the agent"),
    "agent_done": ("wf3", "Done"),
    "agent_failed": ("wf3", "Failed"),
}
MAX_LOG = 4 * 2**20   # bytes a session log may grow to before its older half is dropped
KEEP_LOG = 2 * 2**20
TAIL = 64 * 1024      # bytes of the log a page first shows
CHUNK = 256 * 1024    # most bytes one poll returns
LINE = 2000           # characters of one line of streamed output kept
GAME = {
    "game_soak": "Play 100 bot games",
    "game_code": "Reproduce and repair",
    "game_check": "Regression and full soak",
    "game_review": "Independent review",
    "game_push": "Publish to main",
    "game_live": "Check the live game",
    "game_done": "Done",
    "game_failed": "Failed",
}

def redact(text):
    """Remove known authentication material before it can enter a session log."""
    text = re.sub(r"/research/[a-zA-Z0-9_-]{32}", "/research/[redacted]", text)
    for name, value in os.environ.items():
        if len(value) >= 8 and name.upper().endswith(("_KEY", "_SECRET", "_TOKEN", "_PASSWORD")):
            text = text.replace(value, "[redacted]")
    text = re.sub(r"(?i)\b(?:github_pat_|gh[pousr]_|sk-)[a-z0-9_-]{12,}", "[redacted]", text)
    text = re.sub(r"(?im)((?:authorization|cookie|password|api[_-]?key|access_token|elves_token)"
                  r"""["']?\s*[:=]\s*).*""", r"\1[redacted]", text)
    return re.sub(r"(?im)^.*(?:-----\w+ .*PRIVATE KEY-----|^[A-Za-z0-9+/]{64,}={0,2}$).*?$",
                  "[redacted]", text)

def log_path(cfg: dict, tid: int) -> Path:
    return Path(cfg["paths"]["work"]).expanduser() / f"{tid}.session.log"

def append(cfg: dict, tid: int, text: str) -> None:
    """Add to a task's session log. Never raises: the log is for watching, not for the run."""
    try:
        p = log_path(cfg, tid)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file() and p.stat().st_size > MAX_LOG:
            with open(p, "rb") as f:
                f.seek(-KEEP_LOG, 2)
                keep = f.read()
            keep = keep[keep.find(b"\n") + 1:]
            p.write_bytes(b"[older lines dropped]\n" + keep)
        text = redact(text)
        with os.fdopen(os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600),
                       "a", encoding="utf-8", errors="replace") as f:
            f.write(text if text.endswith("\n") else text + "\n")
    except OSError:
        pass

def event(cfg: dict, tid: int, text: str) -> None:
    """One line of what night-elves did, stamped with the local time."""
    append(cfg, tid, f"[{datetime.now():%H:%M:%S}] {text}")

def set_stage(cfg: dict, conn, tid: int, node: str | None, label: str = "",
              backend: str | None = None) -> None:
    """Record the step a task is at (None when no run is working on it). updated_at is left
    alone: it says when the task last changed, and a finished task's is when it finished."""
    value = None
    if node:
        if node not in NODES and node not in GAME:
            raise ValueError(f"unknown stage {node!r}")
        label = redact(label or GAME.get(node) or NODES[node][1])
        value = json.dumps({"node": node, "label": label, "backend": backend,
                            "since": datetime.now().astimezone().isoformat(timespec="seconds")})
        event(cfg, tid, f"== {label}" + (f" ({backend})" if backend else ""))
    conn.execute("UPDATE tasks SET stage=? WHERE id=?", (value, tid))
    conn.commit()

def stage(t, release=None) -> dict | None:
    """Where a task is on the workflow: {"node", "figure", "label", "backend", "since",
    "running"}, or None for a queued task that no run has picked up. A finished task is at
    its path's Done or Failed box."""
    keys = t.keys()
    status = t["status"]
    agent = t["tier"] == "agent"
    if status == "done":
        node, extra = ("agent_done" if agent else "answer_done"), {}
    elif status == "failed":
        node, extra = ("agent_failed" if agent else "answer_failed"), {}
    elif status == "queued" and release and release["state"] in ("published", "ready"):
        node = "game_live" if release["state"] == "published" else "game_push"
        extra = {"label": "Waiting for GitHub Pages" if node == "game_live" else "Waiting to retry publication"}
    elif status in ("planning", "running", "review") or (status == "queued" and _classifying(t)):
        try:
            extra = json.loads(t["stage"]) if "stage" in keys and t["stage"] else {}
        except ValueError:
            extra = {}
        node = extra.get("node")
        if node not in NODES and node not in GAME:
            node = ("agent_review" if agent else "review") if status == "review" else (
                ("agent_local" if agent else "local_answer") if status == "running" else "pickup")
            extra = {}
    else:
        return None
    if ((t["tier"] == "job" and t["source"] != "night-elves-soak") or
            ("source" in keys and t["source"] == "panzer-repair")):
        if status in ("failed", "done"):
            node = "game_" + status
        elif node not in GAME:
            node = {"check":"game_check", "agent_review":"game_review"}.get(node, "game_code")
    figure, label = ("wf4", GAME[node]) if node in GAME else NODES[node]
    return {"node": node, "figure": figure, "label": extra.get("label") or label,
            "backend": extra.get("backend") or (t["backend"] if status in ("done", "failed") else None),
            "since": extra.get("since"), "running": status not in ("done", "failed")}

def _classifying(t) -> bool:
    try:
        return "stage" in t.keys() and bool(t["stage"]) and json.loads(t["stage"])["node"] == "classify"
    except (ValueError, KeyError, TypeError):
        return False

def read(cfg: dict, tid: int, offset: int = -1) -> tuple[str, int, bool]:
    """Part of a session log: (text, the offset to ask for next, whether lines were skipped).
    offset < 0 is its last TAIL bytes; an offset past the end (the log was cut down meanwhile)
    starts again from its end part."""
    p = log_path(cfg, tid)
    try:
        with open(p, "rb") as f:
            size = f.seek(0, 2)
            skipped = False
            if offset < 0 or offset > size:
                offset = max(size - TAIL, 0)
                skipped = offset > 0
            f.seek(offset)
            data = f.read(CHUNK)
    except OSError:
        return "", 0, False
    if skipped and b"\n" in data:  # start on a whole line
        cut = data.find(b"\n") + 1
        data, offset = data[cut:], offset + cut
    if len(data) == CHUNK and b"\n" in data:  # stop on one; the rest comes next time
        data = data[:data.rfind(b"\n") + 1]
    return data.decode("utf-8", errors="replace"), offset + len(data), skipped

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

class Stream:
    """Turns a command's stdout, as it arrives, into readable lines for the session log. The
    JSON event formats the agents print (see backends.parse_output) become what the agent
    said and the commands it ran; anything else is kept as it is."""
    def __init__(self, cfg: dict, tid: int, kind: str = "text"):
        self.cfg, self.tid, self.kind = cfg, tid, kind
        self.network = None
        self.rest = ""
        self.said: list[str] = []  # Command Code streams its words as deltas

    def __call__(self, chunk: str) -> None:
        text = self.rest + chunk
        lines = text.split("\n")
        self.rest = lines.pop()
        out = [s for line in lines if (s := self.line(line)) is not None]
        if out:
            append(self.cfg, self.tid, "\n".join(out))

    def close(self) -> None:
        if self.rest:
            self("\n")
        if self.said:
            append(self.cfg, self.tid, "".join(self.said).strip())
            self.said = []

    def line(self, raw: str) -> str | None:
        raw = ANSI.sub("", raw).rstrip("\r")
        if not raw.strip():
            return None
        try:
            ev = json.loads(raw)
        except ValueError:
            return raw[:LINE]
        if not isinstance(ev, dict):
            return raw[:LINE]
        return self.event(ev, raw)

    def event(self, ev: dict, raw: str) -> str | None:
        typ = ev.get("type")
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        inner = ev.get("event") if isinstance(ev.get("event"), dict) else {}
        # opencode run --format json
        if part:
            if typ == "text" and part.get("text"):
                return _clip(part["text"].strip())
            if typ in ("tool_use", "tool") or part.get("type") == "tool":
                state = part.get("state") or {}
                if self.network is not None:
                    before = self.network.count
                    self.network.observe(part.get("tool"), state)
                    if before == 0 and self.network.count:
                        event(self.cfg, self.tid, "Sandbox blocked a direct connection. "
                              "Three denials without a successful web request stop this attempt.")
                inp = state.get("input") or {}
                what = inp.get("command") or inp.get("filePath") or inp.get("path") or inp.get(
                    "pattern") or inp.get("url") or ""
                head = f"$ {what}" if part.get("tool") in ("bash", "shell") else f"[{part.get('tool')}] {what}"
                if state.get("status") == "completed" and isinstance(state.get("output"), str):
                    out = state["output"].strip()
                    return _clip(head) + (("\n" + _indent(out)) if out else "")
                if state.get("status") == "error":
                    return _clip(f"{head}\n  error: {state.get('error')}")
                return _clip(head)
            if typ == "step_finish":
                t = part.get("tokens") or {}
                return f"  (step done: {t.get('input', 0)} tokens in, {t.get('output', 0)} out)"
            if typ in ("step_start", "reasoning"):
                return None
        # codex exec --json
        if item:
            kind = item.get("type")
            if typ == "item.completed" and kind == "agent_message":
                return _clip(str(item.get("text") or "").strip())
            if kind == "command_execution" and typ == "item.completed":
                out = str(item.get("aggregated_output") or "").strip()
                return _clip(f"$ {item.get('command')}  (exit {item.get('exit_code')})") + (
                    "\n" + _indent(out) if out else "")
            if kind == "file_change" and typ == "item.completed":
                return "files changed: " + ", ".join(
                    str(c.get("path")) for c in item.get("changes") or [] if isinstance(c, dict))
            if kind == "reasoning":
                return None
            if typ == "item.started" and kind == "command_execution":
                return None
        # cmd -p --output-format json
        if inner:
            if inner.get("type") == "text_delta":
                self.said.append(str(inner.get("delta") or ""))
                return None
            if inner.get("type") == "message_end" and self.said:
                text, self.said = "".join(self.said).strip(), []
                return _clip(text) if text else None
            if inner.get("type") == "run_error":
                return f"error: {(inner.get('error') or {}).get('message') or inner}"
            return None
        # claude -p --output-format json / stream-json
        if typ == "assistant" and isinstance(ev.get("message"), dict):
            bits = []
            for b in ev["message"].get("content") or []:
                if b.get("type") == "text" and b.get("text"):
                    bits.append(b["text"].strip())
                elif b.get("type") == "tool_use":
                    inp = b.get("input") or {}
                    bits.append(f"[{b.get('name')}] " + str(inp.get("command") or inp.get("file_path")
                                                             or inp.get("pattern") or "")[:400])
            return _clip("\n".join(bits)) if bits else None
        if typ == "result" or "result" in ev:
            text = str(ev.get("result") or ev.get("finalText") or "").strip()
            return "-- final reply --\n" + _clip(text, 20000) if text else None
        if typ in ("turn.completed", "turn.started", "thread.started", "system", "user"):
            return None
        if typ in ("error", "turn.failed"):
            return f"error: {ev.get('message') or ev.get('error')}"
        return None  # unknown structured events may contain private reasoning or metadata

def _clip(text: str, n: int = LINE * 4) -> str:
    return text if len(text) <= n else text[:n] + f" … [{len(text) - n} more characters]"

def _indent(text: str, lines: int = 40) -> str:
    rows = text.splitlines()
    more = f"\n  … [{len(rows) - lines} more lines]" if len(rows) > lines else ""
    return "\n".join("  " + r[:LINE] for r in rows[:lines]) + more
