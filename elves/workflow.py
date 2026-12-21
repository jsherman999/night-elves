"""Explain workflow: flowcharts of what happens to a task, drawn from the live config.

Three figures: how a task reaches a path, how a written answer is produced and checked, and
how an agent task is worked, checked and retried. The boxes name the backends and models this
config.toml actually routes to, so the page stays true when the roles change. The figures are
inline SVG, coloured by who pays for the step.

`python -m elves.workflow DIR` writes the figures as SVG files (for the README), drawn for the
example setup."""
from __future__ import annotations
import re, sys
from html import escape as e
from pathlib import Path
from . import pages, policy

# Who pays for a step decides its colour; the pairs are the page's own status colours.
KINDS = {"step": ("var(--card)", "var(--edge)"), "local": ("var(--done-bg)", "var(--done)"),
         "plan": ("var(--run-bg)", "var(--run)"), "api": ("var(--queued-bg)", "var(--queued)"),
         "fail": ("var(--bad-bg)", "var(--bad)"), "end": ("var(--card)", "var(--ink)")}
LEGEND = (("local", "runs on this Mac: free"),
          ("plan", "a flat-rate plan (claude.ai or ChatGPT): not billed per call"),
          ("api", "the Claude API: billed to the monthly credit"),
          ("fail", "a failure, and what happens next"))
LIGHT = {"--card": "#ffffff", "--edge": "#8d897f", "--ink": "#1d1d1f", "--done-bg": "#dcf3e3",
         "--done": "#1d7a3a", "--run-bg": "#dde9ff", "--run": "#1f5fbf", "--queued-bg": "#fff4cc",
         "--queued": "#8a6d00", "--bad-bg": "#fde2df", "--bad": "#b3261e"}
CHAR = 6.7  # px a character takes at the label size, near enough to check that text fits

CSS = """
.wf figure{margin:0 0 1.2em}.wf figcaption{font-size:.9em;color:var(--mute);margin:.6em 0 0;max-width:62em}
.wf .fig{overflow-x:auto;padding:14px}.wf svg{display:block;width:100%;min-width:760px;max-width:980px;
height:auto;margin:0 auto;color:var(--ink)}
.wf svg text{font:12.5px -apple-system,system-ui,sans-serif;fill:currentColor}
.wf svg .b{font-weight:650}.wf svg .s{font-size:11.5px;opacity:.82}.wf svg .l{font-size:11.5px;font-style:italic}
.wf .legend{display:flex;flex-wrap:wrap;gap:6px 20px;font-size:.85em;color:var(--mute);margin:.2em 0 1em}
.wf .sw{display:inline-block;width:14px;height:14px;border-radius:4px;border:1.5px solid;margin-right:6px;
vertical-align:-3px}
.wf table{border-collapse:collapse;width:100%;font-size:.86em}
.wf th,.wf td{padding:11px 14px;border-top:1px solid var(--line);text-align:left;vertical-align:top}
.wf tr:first-child th{background:var(--raised);border-top:0;color:var(--mute);font-weight:600}
@media (max-width:835px) {
  .wf figure:before { content:"↔ Scroll sideways to view the full diagram"; display:block;
    color:var(--mute); font-size:13px; margin-bottom:6px }
}
.wf p.lead{max-width:62em;margin:12px 0 18px;color:var(--mute)}
"""

class Fig:
    """A flowchart on a fixed canvas. Nodes are placed by their centre; lines are drawn
    through the points given, with an arrowhead at the end."""
    def __init__(self, ident: str, w: int, h: int, label: str):
        self.ident, self.w, self.h, self.label = ident, w, h, label
        self.out: list[str] = []
        self.fits: list[tuple[str, float, float]] = []  # (line, its width, the room it has)
        self.keys: list[str] = []  # the steps of a run that boxes stand for

    def _text(self, x, y, lines, room):
        n = len(lines)
        top = y - (n - 1) * 7.5 + 4
        for i, line in enumerate(lines):
            cls = "b" if i == 0 else "s"
            self.fits.append((line, len(line) * CHAR, room))
            self.out.append(f'<text class="{cls}" x="{x}" y="{top + i * 15:.1f}" text-anchor="middle">'
                            f"{e(line)}</text>")

    def box(self, x, y, w, h, lines, kind="step", key=None):
        """key: the step of a run this box stands for (live.NODES), so a running task's page
        can light it."""
        fill, stroke = KINDS[kind]
        rx = h / 2 if kind == "end" else 9
        width = 2 if kind == "end" else 1.4
        self._open(key)
        self.out.append(f'<rect x="{x - w / 2}" y="{y - h / 2}" width="{w}" height="{h}" rx="{rx}" '
                        f'style="fill:{fill};stroke:{stroke};stroke-width:{width}"/>')
        self._text(x, y, lines, w - 16)
        self._close(key)

    def ask(self, x, y, w, h, lines, key=None):
        """A decision: a diamond."""
        pts = f"{x},{y - h / 2} {x + w / 2},{y} {x},{y + h / 2} {x - w / 2},{y}"
        self._open(key)
        self.out.append(f'<polygon points="{pts}" style="fill:var(--card);stroke:var(--ink);'
                        'stroke-width:1.4"/>')
        self._text(x, y, lines, w * 0.66)
        self._close(key)

    def _open(self, key):
        if key:
            self.keys.append(key)
            self.out.append(f'<g data-stage="{e(key)}">')

    def _close(self, key):
        if key:
            self.out.append("</g>")

    def line(self, pts, label="", at=None, anchor="start", arrow=True, dashed=False):
        d = "M" + " L".join(f"{x},{y}" for x, y in pts)
        end = f' marker-end="url(#{self.ident}-a)"' if arrow else ""
        dash = ' stroke-dasharray="5 4"' if dashed else ""
        self.out.append(f'<path d="{d}" fill="none" stroke="currentColor" stroke-width="1.4"'
                        f"{end}{dash}/>")
        if label:
            x, y = at or (pts[0][0] + 6, pts[0][1] - 6)
            self.out.append(f'<text class="l" x="{x}" y="{y}" text-anchor="{anchor}">{e(label)}</text>')

    def note(self, x, y, text, anchor="start"):
        """A line's label, placed on its own (a second line of one, or one clear of a node)."""
        self.out.append(f'<text class="l" x="{x}" y="{y}" text-anchor="{anchor}">{e(text)}</text>')

    def svg(self, static: bool = False) -> str:
        marker = (f'<defs><marker id="{self.ident}-a" viewBox="0 0 10 10" refX="9" refY="5" '
                  'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
                  '<path d="M0,0 L10,5 L0,10 z" fill="currentColor"/></marker></defs>')
        body = "".join(self.out)
        if not static:
            return (f'<svg viewBox="0 0 {self.w} {self.h}" role="img" aria-label="{e(self.label)}">'
                    f"{marker}{body}</svg>")
        # A file on its own: the page's colours and type are written in, on a white ground.
        body = re.sub(r'<g data-stage="[^"]*">|</g>', "", body)
        body = re.sub(r"var\((--[a-z-]+)\)", lambda m: LIGHT[m.group(1)], body)
        body = (body.replace('class="b"', 'font-weight="650"')
                .replace('class="s"', 'font-size="11.5" opacity=".82"')
                .replace('class="l"', 'font-size="11.5" font-style="italic"'))
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.w} {self.h}" '
                f'width="{self.w}" height="{self.h}" role="img" aria-label="{e(self.label)}" '
                'font-family="-apple-system,system-ui,Helvetica,Arial,sans-serif" font-size="12.5" '
                f'fill="{LIGHT["--ink"]}" color="{LIGHT["--ink"]}">'
                f'<rect width="{self.w}" height="{self.h}" fill="#ffffff"/>{marker}{body}</svg>')

class Setup:
    """The config, read the way the figures need it: who fills each role, and what it is."""
    def __init__(self, cfg: dict):
        self.cfg, self.roles, self.backends = cfg, cfg["roles"], cfg["backends"]

    def name(self, role: str) -> str:
        """The backend in a role, if it is configured and switched on; else "". For a role
        that lists several, the first of them that is."""
        return next(iter(self.all(role)), "")

    def all(self, role: str) -> list[str]:
        return [n for n in policy.names(self.cfg, role)
                if n in self.backends and self.backends[n].get("enabled", True)]

    def model(self, backend: str) -> str:
        c = self.backends.get(backend) or {}
        argv = c.get("argv", [])
        m = c.get("model") or (argv[argv.index("-m") + 1] if "-m" in argv[:-1] else "")
        m = m.rsplit("/", 1)[-1]
        if not m:
            m = next((a for a in argv if a in ("claude", "codex", "opencode")), "")
            m = {"claude": "Claude Code", "codex": "Codex", "opencode": "opencode"}.get(m, m)
        return m[:24]

    def kind(self, backend: str) -> str:
        c = self.backends.get(backend) or {}
        if c.get("type") == "openai_compat" or "opencode" in c.get("argv", []):
            return "local"
        return "api" if c.get("type") == "anthropic_api" else "plan"

    def tag(self, backend: str, room: int = 40) -> str:
        """`name (model)`, cut to the characters a box has room for."""
        name = backend[:16]
        m = self.model(backend)[:max(room - len(name) - 3, 0)]
        return f"{name} ({m})" if m else name

    def hours(self, backend: str) -> str:
        c = self.backends.get(backend) or {}
        if c.get("type") == "anthropic_api":
            return "tonight's API allowance"
        bits = []
        if c.get("window"):
            bits.append(f"{c['window'][0]:02d}:00-{c['window'][1]:02d}:00")
        if c.get("type") == "command":
            limit = policy.command_limit(c)
            bits.append("no daily run limit" if limit is None else f"{limit} runs a night")
        return ", ".join(bits) or "any hour"

def routing(s: Setup) -> Fig:
    f = Fig("wf1", 900, 470, "How a queued task reaches the written-answer path or the agent path")
    local = s.name("local") or "the local model"
    sizer = s.roles.get("classifier") or local
    f.box(450, 34, 320, 44, ["A task is queued", "from the CLI, the web page, a phone or SMS"], "end")
    f.box(450, 116, 400, 48, ["A run picks it up", "nightly, or within a minute of a scheduled time"],
          key="pickup")
    f.ask(450, 212, 220, 84, ["Which tier", "was chosen?"])
    if sizer == "off":
        f.box(450, 326, 320, 52, ["Not sized up", "the classifier is off: auto means an answer"],
              key="classify")
    else:
        f.box(450, 326, 320, 52, ["It is sized up, once", f"{sizer[:18]} sorts it: tools, web or answer"],
              s.kind(sizer), key="classify")
    f.box(170, 430, 300, 50, ["Written-answer path", "figure 2"], "end")
    f.box(730, 430, 300, 50, ["Agent path", "figure 3"], "end")
    f.line([(450, 56), (450, 91)])
    f.line([(450, 140), (450, 169)])
    f.line([(450, 254), (450, 299)], "auto", (458, 280))
    f.line([(340, 212), (100, 212), (100, 404)], "local or frontier", (330, 204), "end")
    f.line([(560, 212), (800, 212), (800, 404)], "agent", (570, 204))
    f.line([(400, 352), (400, 380), (240, 380), (240, 404)], "web or answer", (392, 373), "end")
    f.line([(500, 352), (500, 380), (660, 380), (660, 404)], "needs tools", (508, 373))
    return f

def answers(s: Setup) -> Fig:
    f = Fig("wf2", 900, 800, "How a written answer is produced, reviewed, retried and escalated")
    local, api, sub = s.name("local"), s.name("frontier_api"), s.name("frontier_sub")
    vision = s.name("local_vision")
    claude = api or sub
    second, stand_in = s.name("second_opinion"), s.name("stand_in")
    second, stand_in = (second, stand_in) if second else (stand_in, "")
    spare = s.name("local_review") or local
    f.box(300, 34, 280, 42, ["A written-answer task", "tier auto, local or frontier"], "end")
    f.ask(300, 128, 250, 90, ["Frontier tier, or", "needs the web?"])
    if claude:
        other = f"{sub[:18]} when the API allowance is gone" if api and sub else "no fallback is set up"
        f.box(700, 128, 300, 64, ["Claude answers, and can search the web" if api
                                  else "Claude answers", s.tag(claude), other], s.kind(claude),
              key="frontier")
    else:
        f.box(700, 128, 300, 64, ["It waits", "no Claude backend is set up"], "fail", key="frontier")
    f.ask(300, 250, 250, 90, ["Images or PDFs", "attached?"])
    if vision:
        exact = s.name("precision_vision")
        lines = ([f"Images and PDFs · {s.model(vision) or vision[:18]}",
                  f"Exact PDF fields · {s.model(exact) or exact[:18]}"]
                 if exact else ["A local vision model reads them", s.tag(vision)])
        f.box(700, 250, 300, 52, lines, "local", key="vision")
    else:
        f.box(700, 250, 300, 52, ["Claude reads them", "no local vision model is set up"],
              s.kind(claude) if claude else "fail", key="vision")
    f.box(300, 366, 300, 52, ["The local model answers", s.tag(local) if local else "none set up"], "local",
          key="local_answer")
    if stand_in:
        who = f"{second[:12]}, then {stand_in[:12]}, {spare[:12]}"
    elif second:
        who = f"{second[:16]}; {spare[:16]} if it can't"
    else:
        who = spare[:30]
    f.box(300, 456, 300, 52, ["A reviewer checks the answer", who],
          s.kind(second) if second else "local", key="review")
    f.ask(300, 552, 200, 80, ["PASS?"])
    f.box(700, 552, 240, 46, ["Done", "saved; in the morning digest"], "end", key="answer_done")
    f.ask(300, 668, 230, 86, ["Rejected", "twice?"])
    if claude:
        f.box(700, 668, 300, 52, ["Claude takes the task over", s.tag(claude)], s.kind(claude),
              key="escalate")
    else:
        f.box(700, 668, 300, 52, ["The local model tries once more", "there is no Claude to hand it to"],
              "local", key="escalate")
    f.box(700, 762, 240, 46, ["Failed", "after 3 failed attempts"], "fail", key="answer_failed")
    f.line([(300, 55), (300, 82)])
    f.line([(425, 128), (549, 128)], "yes", (433, 120))
    f.line([(300, 173), (300, 204)], "no", (308, 193))
    f.line([(425, 250), (549, 250)], "yes", (433, 242))
    f.line([(300, 295), (300, 339)], "no", (308, 318))
    f.line([(300, 392), (300, 429)])
    f.line([(300, 482), (300, 511)])
    f.line([(400, 552), (579, 552)], "yes", (408, 544))
    f.line([(300, 592), (300, 624)], "no", (308, 612))
    f.line([(185, 668), (60, 668), (60, 366), (149, 366)], "no", (176, 660), "end")
    f.note(68, 500, "again, with")
    f.note(68, 515, "the feedback")
    f.line([(415, 668), (549, 668)], "yes", (423, 660))
    f.line([(700, 642), (700, 576)], "its answer is kept", (708, 612))
    f.line([(700, 694), (700, 738)], "if that fails too", (708, 720))
    f.line([(850, 128), (880, 128), (880, 552), (821, 552)], "not reviewed", (874, 400), "end")
    f.line([(850, 250), (880, 250)], arrow=False)
    return f

def agents(s: Setup) -> Fig:
    f = Fig("wf3", 920, 1010, "How an agent task is worked, checked, reviewed, retried and escalated")
    la, ca = s.name("local_agent"), s.name("agent")
    review, handoff = s.name("agent_review"), s.name("agent_handoff")
    stand_in = s.name("stand_in")
    if stand_in:  # it does a manager's job when that one can't, or isn't switched on
        review = review or (stand_in if s.roles.get("agent_review") else "")
        handoff = handoff or (stand_in if s.roles.get("agent_handoff") else "")
    lim = s.cfg["limits"]
    hard, after, most, outs = (lim["hard_priority"], lim["escalate_after"], lim["max_attempts"],
                               lim["max_timeouts"])
    f.box(450, 34, 320, 44, ["An agent task", "work that needs tools, in its own workspace"], "end")
    f.ask(450, 132, 260, 92, [f"Priority 1-{hard}, or", f"{after} failed attempt{'' if after == 1 else 's'}?"])
    if ca:
        f.box(775, 132, 260, 64, ["Claude's agent works on it", s.tag(ca, 36), s.hours(ca)], s.kind(ca),
              key="agent_claude")
    else:
        f.box(775, 132, 260, 64, ["No Claude agent is set up", "the local agent keeps the task"], "fail",
              key="agent_claude")
    if la:
        trial = s.name("local_agent_trial")
        small = s.name("small_agent_trial")
        lines = ([f"Routine code · {s.model(trial) or trial[:18]}"] if trial else [])
        if small:
            lines.append(f"Tested edits · {s.model(small) or small[:16]}")
        label = "Repairs" if trial else "Default"
        lines.append(f"{label} · {s.model(la) or la[:14]}")
        if not trial and not small:
            lines = ["The local agent works on it", s.tag(la), s.hours(la)]
        f.box(450, 248, 280, 58, lines, s.kind(la), key="agent_local")
    else:
        f.box(450, 248, 280, 58, ["No local agent is set up", "every agent task goes to Claude's agent"],
              key="agent_local")
    f.ask(450, 368, 250, 90, ["How did the", "run end?"])
    if handoff:
        f.box(140, 368, 250, 76, ["It ran out of time", f"{handoff[:18]} leaves a handoff note;",
                                  "the next run continues the session"], s.kind(handoff), key="handoff")
    else:
        f.box(140, 368, 250, 76, ["It ran out of time", "the next run continues the session",
                                  "(no manager set to leave a note)"], key="handoff")
    f.box(775, 368, 260, 76, ["It crashed, or the backend is down", "one attempt lost; it waits for the",
                              "next run. 3 errors rest a backend"], "fail", key="crashed")
    f.ask(450, 484, 250, 86, ["Did it end with", "STATUS: DONE?"])
    f.box(450, 588, 280, 52, ["night-elves runs its CHECK command", "in a sandbox with no network"],
          key="check")
    f.ask(450, 684, 220, 80, ["Did it exit 0?"])
    if review:
        f.box(450, 782, 280, 52, [f"{review[:18]} reads the workspace",
                                  f"{stand_in[:18]} if it can't" if stand_in not in ("", review)
                                  else "the local agent's work only"], s.kind(review), key="agent_review")
    else:
        f.box(450, 782, 280, 52, ["No second reader", "roles.agent_review is not set"], key="agent_review")
    f.ask(450, 878, 220, 80, ["PASS?"])
    f.box(450, 976, 330, 50, ["Done", "GitHub push requires an authorized target"], "end",
          key="agent_done")
    f.box(775, 684, 260, 76, ["A failed attempt", "the reason goes back to the agent,",
                              "which carries on in its session"], "fail", key="retry")
    f.box(775, 976, 220, 50, ["Failed", f"after {most} failed attempts"], "fail", key="agent_failed")
    f.line([(450, 56), (450, 85)])
    f.line([(580, 132), (644, 132)], "yes", (586, 124))
    f.line([(450, 178), (450, 218)], "no", (458, 204))
    f.line([(450, 277), (450, 322)])
    f.line([(775, 164), (775, 300), (450, 300)], arrow=False)
    f.line([(325, 368), (266, 368)])
    f.line([(140, 330), (140, 132), (319, 132)])
    f.note(148, 236, "not a failed attempt")
    f.note(148, 251, f"({outs} time-outs fail it)")
    f.line([(575, 368), (644, 368)], "error", (581, 360))
    f.line([(450, 413), (450, 440)], "it replied", (458, 432))
    f.line([(450, 527), (450, 561)], "yes", (458, 549))
    f.line([(450, 614), (450, 643)])
    f.line([(450, 724), (450, 755)], "yes", (458, 744))
    f.line([(450, 808), (450, 837)])
    f.line([(450, 918), (450, 950)], "yes", (458, 938))
    f.line([(575, 484), (775, 484), (775, 645)], "no, or no STATUS line", (583, 476))
    f.line([(560, 684), (644, 684)], "no", (568, 676))
    f.line([(560, 878), (720, 878), (720, 723)], "FAIL", (568, 870))
    f.line([(830, 722), (830, 950)], f"the {_nth(most)} time", (838, 840))
    f.line([(905, 684), (912, 684), (912, 70), (450, 70)], "tries again", (906, 60), "end", arrow=False)
    return f

def _nth(n: int) -> str:
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, f"{n}th")

FAILURES = (
    ("A reviewer rejects an answer, or an agent's check fails",
     "A failed attempt. The reason is sent back and the task is tried again straight away; an "
     "agent continues its session. After {after} failed attempts Claude takes the task; after "
     "{most} it is marked failed."),
    ("An agent runs out of time",
     "Not a failed attempt: its files and session are kept, the others get their turn, and it "
     "continues. It counts towards moving to Claude's agent, and {outs} time-outs fail it."),
    ("A backend errors (the model server is down, a tool crashed)",
     "One attempt lost, and the task waits for the next run. Three errors in a row rest that "
     "backend for the remainder of the run; an agent that worked and then failed doesn't count."),
    ("Claude Code needs a new login before it can start",
     "A failed login costs no attempt or run slot. Check elf auth on the worker Mac. "
     "When enabled, eligible jobs can use one reviewed local retry per night."),
    ("An agent reports a blocked push without an authorized target",
     "The task stops and keeps its files. On the signed-in site, choose one "
     "owner/repo@branch and use Save and queue with push when App publishing is enabled."),
    ("A reviewed GitHub App push fails",
     "Check installation access and branch rules. Retry push only republishes the saved "
     "commit without calling the coding agent again. The host verifies the remote branch."),
    ("No backend can take the task now",
     "It stays queued: outside a backend's hours, out of its runs for the night, or tonight's "
     "API allowance is spent. Nothing is lost and no attempt is counted."),
    ("The task reaches its API spending limit",
     "Failed at once, since trying again would be refused again ([budget] max_usd_per_task)."),
    ("A reviewer or the agent's manager can't answer",
     "A stand-in can review the work. If no reviewer can give a verdict, the task waits. "
     "The next run rechecks saved agent work and asks for a review again."),
    ("A task failed, or its result isn't what you wanted",
     "On the task's page: Run again, or add instructions and resubmit. Guide / fix has a "
     "frontier model read the run and write those instructions for you to edit."),
)

def figures(cfg: dict) -> list[tuple[Fig, str, str]]:
    """(figure, heading, caption) for the three flowcharts."""
    s = Setup(cfg)
    b = cfg["budget"]
    return [
        (routing(s), "1. From the queue to a path",
         "The tier you pick decides the path. An auto task is read once by a local model, which "
         "sorts it by what it needs; one that needs tools becomes an agent task. Tasks run one at "
         "a time: scheduled ones that are due first, then by priority, then oldest first."),
        (answers(s), "2. Written answers",
         "The local model answers and a second model reviews it. This is the first half of the "
         "billing cycle; in the second half Claude also plans and reviews local work, and in the "
         f"last {b['endgame_days']} days it answers priority 1-{cfg['limits']['hard_priority']} tasks "
         "itself, so that API credit about to expire is used."),
        (agents(s), "3. Agent tasks",
         "An agent is never taken at its word: it must end with STATUS: DONE and a CHECK command, "
         "night-elves runs that command itself, and a second model reads the local agent's work "
         "before it is accepted."),
    ]

def render(cfg: dict, links: bool = True) -> str:
    """The page. links: the full site (the view-only listener has no queue to go back to)."""
    lim = cfg["limits"]
    s = Setup(cfg)
    body = ["<div class=wf>",
            "<h1>How a task is worked</h1>",
            '<p><a href="/workflow?preview=1">Preview a running task and its log →</a></p>',
            "<p class=lead>What night-elves decides at each step, which model does the work, and "
            "what happens when a step fails. The boxes name the backends this Mac is set up to "
            "use right now.</p>",
            "<div class=legend>" + "".join(
                f"<span><i class=sw style='background:{KINDS[k][0]};border-color:{KINDS[k][1]}'></i>"
                f"{e(text)}</span>" for k, text in LEGEND) + "</div>"]
    for fig, heading, caption in figures(cfg):
        body.append(f"<h2>{e(heading)}</h2><figure><div class='card fig' tabindex=0>{fig.svg()}</div>"
                    f"<figcaption>{e(caption)}</figcaption></figure>")
    rows = "".join(
        f"<tr><td><b>{e(what)}</b></td><td>{e(then.format(after=lim['escalate_after'], most=lim['max_attempts'], outs=lim['max_timeouts']))}</td></tr>"
        for what, then in FAILURES)
    body.append("<h2>When something goes wrong</h2><div class='card scroll' tabindex=0><table><tr><th>What happens"
                f"<th>What night-elves does</tr>{rows}</table></div>")
    paid = {"local": "free", "plan": "flat-rate plan, not billed per call", "api": "billed per token"}
    used = []
    for role, text in dash_roles().items():
        n = s.name(role)
        if n:
            used.append(f"<tr><td><b>{e(role)}</b></td><td>{e(text)}</td><td>{e(s.tag(n))}</td>"
                        f"<td>{e(paid[s.kind(n)])}</td><td>{e(s.hours(n))}</td></tr>")
    body.append("<h2>Who does what on this Mac</h2><div class='card scroll' tabindex=0><table><tr><th>Role<th>Its job"
                f"<th>Backend (model)<th>Paid by<th>Held back by</tr>{''.join(used)}</table></div>"
                "<p class=hint>Roles are set under [roles] in config.toml; a role left empty is not "
                "listed.</p>")
    body.append(f"</div><style>{CSS}</style>")
    return pages.page("Workflow", "".join(body), section="Workflow", readonly=not links)

TITLES = {"wf1": "From the queue to a path", "wf2": "Written answers", "wf3": "Agent tasks",
          "wf4": "Panzer War"}

def game_figure(cfg, task):
    from .live import GAME
    keys = ["game_soak"]
    if task["tier"] != "job":
        keys += ["game_code", "game_check", "game_review"]
        if cfg["jobs"]["panzer_publish"]:
            keys += ["game_push", "game_live"]
    keys.append("game_failed" if task["status"] == "failed" else "game_done")
    f = Fig("wf4", 314, 63*len(keys), "Panzer War checks and repairs")
    for i, key in enumerate(keys):
        y = 31 + 63*i
        if i:
            f.line([(157, y-44), (157, y-20)])
        f.box(157, y, 248, 38, [GAME[key]], "step", key=key)
    return f

# A running task's figure: every box but the one it is at, and every line, muted to grey;
# that box outlined in a glowing neon, and a button that opens the session log.
LIVE_CSS = """
.wf.live .fig{padding:10px;background:var(--card)}
.wf.live svg{min-width:640px;max-width:900px}
.wf.live svg>path,.wf.live svg>text,.wf.live svg>polygon,.wf.live svg>rect,.wf.live svg>g:not(.on){
opacity:.32;filter:grayscale(1);transition:opacity .4s}
.wf.live svg g.on{cursor:pointer;outline:none;--neon:#00e8ff}
.wf.live svg g.on.done{--neon:#39ff88}.wf.live svg g.on.failed{--neon:#ff3db4}
.wf.live svg g.on rect,.wf.live svg g.on polygon{stroke:var(--neon)!important;stroke-width:3!important;
fill:color-mix(in srgb,var(--neon) 10%,var(--card))!important;
filter:drop-shadow(0 0 2px var(--neon)) drop-shadow(0 0 7px var(--neon)) drop-shadow(0 0 16px var(--neon))}
.wf.live svg g.on.running rect,.wf.live svg g.on.running polygon{animation:neon 1.4s ease-in-out infinite alternate}
.wf.live svg g.on:hover rect,.wf.live svg g.on:focus-visible rect,
.wf.live svg g.on:hover polygon,.wf.live svg g.on:focus-visible polygon{stroke-width:4.5!important}
@keyframes neon{from{filter:drop-shadow(0 0 1px var(--neon)) drop-shadow(0 0 4px var(--neon))}
to{filter:drop-shadow(0 0 3px var(--neon)) drop-shadow(0 0 10px var(--neon)) drop-shadow(0 0 22px var(--neon))}}
@media (prefers-reduced-motion:reduce){.wf.live svg g.on.running rect,.wf.live svg g.on.running polygon{animation:none}}
.wf.live .now{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;margin:0 0 10px}
.wf.live .now b{font-weight:650}.wf.live .now small{color:var(--mute)}
.wf.live .now a.open-log{padding:3px 12px;border:1px solid var(--edge);border-radius:999px;font-size:.88em}
.wf.live .dot{width:10px;height:10px;border-radius:50%;background:#00e8ff;box-shadow:0 0 6px #00e8ff,0 0 12px #00e8ff}
.wf.live .dot.done{background:#39ff88;box-shadow:0 0 6px #39ff88}.wf.live .dot.failed{background:#ff3db4;box-shadow:0 0 6px #ff3db4}
dialog.session{background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:12px;padding:0;
width:min(1100px,96vw);height:min(88vh,1000px);flex-direction:column}
dialog.session[open]{display:flex}dialog.session::backdrop{background:rgba(0,0,0,.55)}
dialog.session header{display:flex;align-items:center;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line)}
dialog.session header h3{flex:1;margin:0;font-size:1.05em}
dialog.session header a{padding:3px 12px;border:1px solid var(--edge);border-radius:999px;font-size:.88em}
dialog.session label{display:flex;align-items:center;gap:6px;font-size:.85em;color:var(--mute);white-space:nowrap}
dialog.session label input{width:auto;margin:0}
dialog.session pre{flex:1;margin:0;overflow:auto;padding:12px 16px;background:var(--field);
font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap;word-break:break-word;border-radius:0 0 12px 12px}
dialog.session .state{font-size:.85em;color:var(--mute)}
@media(max-width:650px){
  .wf.live .fig{max-height:55vh;overflow:auto;overscroll-behavior:contain}
  .wf.live svg{min-width:810px}
  dialog.session header{flex-wrap:wrap;gap:8px}
  dialog.session header h3{min-width:55%}
  dialog.session .state{order:4;width:100%}
}
.wf.live[data-figure=wf4] svg{min-width:0;max-width:350px}
"""

def preview(cfg, links=True):
    """An in-browser demonstration, with no real task or server-side log."""
    card = live_figure(cfg, {"id": 0, "status": "running"},
                       {"node": "agent_local", "figure": "wf3", "running": True,
                        "label": "The local agent is working"})
    body = ('<h1>Live workflow preview</h1>'
            '<p class=hint>Example agent task · No job is running in this preview. '
            'Select the glowing step to see the sample log.</p>'
            '<p><button class="quiet mini" id=preview-toggle>Pause preview</button> '
            '<a href="/workflow">All workflows</a></p>' + card)
    return pages.page("Live workflow preview", body, section="Workflow", readonly=not links)

def live_figure(cfg: dict, t, where: dict | None = None) -> str:
    """The figure that holds the step a task is at, that box lit (see live.stage), as a
    card for the task's page. "" for a task no run has picked up."""
    from . import live
    where = where if where is not None else live.stage(t)
    if not where:
        return ""
    fig = (game_figure(cfg, t) if where["figure"] == "wf4" else
           next((f for f, _, _ in figures(cfg) if f.ident == where["figure"]), None))
    if fig is None or where["node"] not in fig.keys:
        return ""
    state = "running" if where["running"] else ("done" if t["status"] == "done" else "failed")
    tip = ("Open the session log" if where["running"] else "Open the session log of the last run")
    svg = fig.svg().replace(
        f'<g data-stage="{where["node"]}">',
        f'<g data-stage="{where["node"]}" class="on {state}" tabindex="0" role="button" '
        f'aria-haspopup="dialog" aria-label="{e(where["label"])}. {tip}">'
        f'<title>{e(where["label"])}: {tip.lower()}</title>', 1)
    since = ""
    if where.get("since"):
        since = f" · since {e(where['since'][11:16])}"
    who = f" · {e(where['backend'])}" if where.get("backend") else ""
    head = ("Where it is now" if where["running"] else "Where it ended")
    title = f"Task #{int(t['id'])}" if t["id"] else "Preview"
    return (f"<section class='card wf live' id=live data-task={int(t['id'])} data-node={e(where['node'])} "
            f"data-figure={e(where['figure'])} data-running={'1' if where['running'] else '0'}>"
            f"<h2>{head} · {e(TITLES[where['figure']])}</h2>"
            f"<div class=now><i class='dot {state}'></i><b id=live-label>{e(where['label'])}</b>"
            f"<small id=live-meta>{who}{since}</small>"
            f"<a href=#session-log class=open-log id=live-open role=button>Open the session log</a></div>"
            f"<div class=fig tabindex=-1>{svg}</div>"
            "<p class=hint>Select the glowing step to follow the session log.</p>"
            f"<dialog class=session id=live-log aria-labelledby=live-title><header>"
            f"<h3 id=live-title>{title} · session log</h3>"
            "<span class=state id=live-state></span>"
            "<label><input type=checkbox id=live-follow checked> Follow</label>"
            "<a href=#live id=live-close role=button>Close</a></header>"
            "<pre id=live-text tabindex=0 aria-live=off></pre></dialog>"
            f"<style>{CSS}{LIVE_CSS}</style><script>{LIVE_JS}</script></section>")

# Polls /t/<id>/live: the step (to move the light) and what the session log has added.
LIVE_JS = r"""
(() => {
  const card = document.getElementById('live');
  if (!card) return;
  const id = card.dataset.task, dlg = document.getElementById('live-log');
  const pre = document.getElementById('live-text'), follow = document.getElementById('live-follow');
  const state = document.getElementById('live-state');
  let offset = -1, timer = null, running = card.dataset.running === '1';
  const lit = () => card.querySelector('g.on');
  function center() {
    const box = card.querySelector('.fig'), node = lit();
    if (!node || !box) return;
    const b = box.getBoundingClientRect(), n = node.getBoundingClientRect();
    box.scrollLeft += n.left + n.width / 2 - b.left - b.width / 2;
    box.scrollTop += n.top + n.height / 2 - b.top - b.height / 2;
  }
  requestAnimationFrame(center);
  const demo = document.getElementById('preview-toggle');
  if (demo) {
    const steps = [
      ['agent_local','The local agent is working','Reproduced an overrun with six units on one hex.'],
      ['check','Running tests','Regression passed. Replaying the 100 bot games.'],
      ['agent_review','Independent review','Checking the changes and replay results.'],
      ['agent_done','Checks complete','Review passed. The example task is complete.']
    ];
    let index = 0, paused = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const label = () => { demo.textContent = paused ? 'Resume preview' : 'Pause preview'; };
    function step() {
      const [node, title, message] = steps[index];
      if (!index) pre.textContent = '';
      pre.textContent += '[' + (index+1) + '/4] ' + title + '\n' + message + '\n\n';
      move({node, label:title, figure:'wf3', running:index<3, status:'done'});
      state.textContent = 'Sample log';
      index = (index + 1) % steps.length;
    }
    demo.onclick = () => { paused = !paused; label(); if (!paused) step(); };
    label(); step();
    setInterval(() => { if (!paused && !document.hidden) step(); }, 4500);
  }
  async function poll() {
    timer = null;
    try {
      const r = await fetch(`/t/${id}/live?from=${offset}`, {headers:{Accept:'application/json'}});
      if (!r.ok) throw Error(`HTTP ${r.status}`);
      const d = await r.json();
      if (d.skipped && offset < 0) pre.textContent = '[earlier lines are in the file on the Studio]\n';
      if (d.text) {
        const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
        pre.append(document.createTextNode(d.text));
        if (follow.checked || atEnd) pre.scrollTop = pre.scrollHeight;
      }
      if (offset < 0 && !d.text && !d.stage?.running) pre.textContent = 'No session log was recorded for this run.';
      offset = d.next;
      running = !!(d.stage && d.stage.running);
      state.textContent = d.status + (running ? ' · updating' : '');
      if (d.stage) move(d.stage);
    } catch (err) {
      state.textContent = 'Could not load the log: ' + err.message;
    }
    if (!running && !dlg.open && !card.closest('.task[data-refresh]') && card.dataset.running === '1') {
      location.reload();
      return;
    }
    if (running || dlg.open) timer = setTimeout(poll, dlg.open ? 2000 : 5000);
  }
  function move(s) {
    if (s.figure !== card.dataset.figure) {  // another figure: draw the page again
      if (!dlg.open) location.reload();
      return;
    }
    document.getElementById('live-label').textContent = s.label;
    document.getElementById('live-meta').textContent =
      [s.backend, s.since && 'since ' + s.since.slice(11,16)].filter(Boolean).join(' · ');
    card.querySelector('.dot').className = 'dot ' + (s.running ? 'running' : s.status);
    if (s.node === card.dataset.node) return;
    const old = lit(), next = card.querySelector(`g[data-stage="${s.node}"]`);
    if (!next) return;
    for (const a of ['class', 'tabindex', 'role', 'aria-haspopup', 'aria-label']) {
      next.setAttribute(a, a === 'class' ? old.getAttribute(a).replace(/\b(running|done|failed)\b/,
        s.running ? 'running' : (s.status === 'done' ? 'done' : 'failed')) : old.getAttribute(a));
      old.removeAttribute(a);
    }
    next.setAttribute('aria-label', s.label + '. Open the session log');
    const title = old.querySelector('title');
    if (title) { title.textContent = s.label + ': open the session log'; next.prepend(title); }
    card.dataset.node = s.node;
    center();
  }
  function open() {
    if (!dlg.open) dlg.showModal();
    pre.focus();
    if (!demo) { clearTimeout(timer); poll(); }
  }
  card.addEventListener('click', ev => {
    if (ev.target.closest('#live-close')) { ev.preventDefault(); dlg.close(); return; }
    if (ev.target.closest('g.on') || ev.target.closest('#live-open')) { ev.preventDefault(); open(); }
  });
  card.addEventListener('keydown', ev => {
    if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.closest && ev.target.closest('g.on')) {
      ev.preventDefault(); open();
    }
  });
  dlg.addEventListener('click', ev => { if (ev.target === dlg) dlg.close() });
  dlg.addEventListener('close', () => { if (!demo && running && !timer) timer = setTimeout(poll, 5000) });
  if (!demo && running) timer = setTimeout(poll, 5000);
  if (location.hash === '#session-log') open();
})();
"""

def dash_roles() -> dict:
    from .dash import ROLE_TEXT  # dash imports pages too; this keeps the import order simple
    return ROLE_TEXT

def example() -> dict:
    """The setup the README describes, for the figures saved as files."""
    from . import config
    from unittest import mock
    with mock.patch.object(config, "find_config", return_value=None):
        cfg = config.load()
    cfg["backends"] = {
        "nano": {"type": "openai_compat", "model": "mistral-5-nano"},
        "qwen4": {"type": "openai_compat", "model": "qwen4-35b-a3b"},
        "inkling_trial": {"type": "command", "argv": ["opencode", "run", "-m",
                                                       "inkling/inkling-2-mini-metal"],
                          "max_runs_per_night": "unlimited"},
        "nano_vision": {"type": "openai_compat", "model": "mistral-5-nano", "vision": True},
        "claude_api": {"type": "anthropic_api", "model": "claude-opus-5-5"},
        "claude_cli": {"type": "command", "argv": ["claude", "-p"], "window": [1, 5]},
        "claude_agent": {"type": "command", "argv": ["claude", "-p"], "window": [1, 7],
                         "max_runs_per_night": 3},
        "nano_agent": {"type": "command", "argv": ["srt", "--", "opencode", "run", "-m",
                                                    "studio-nano/mistral-5-nano"], "max_runs_per_night": "unlimited"},
        "codex": {"type": "command", "argv": ["srt", "--", "codex", "exec"], "max_runs_per_night": 30},
    }
    cfg["roles"].update(local="nano", classifier="qwen4", local_review="qwen4", local_fallback="qwen4",
                        local_vision="nano_vision", precision_vision="nano_vision", vision_fallback="qwen4",
                        small_agent_trial="inkling_trial",
                        local_agent="nano_agent", agent_review="codex", agent_handoff="codex")
    return cfg

if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "assets")
    out.mkdir(parents=True, exist_ok=True)
    for fig, name in zip((f for f, _, _ in figures(example())), ("routing", "answers", "agents")):
        (out / f"workflow-{name}.svg").write_text(fig.svg(static=True) + "\n")
        print(out / f"workflow-{name}.svg")
