"""HTML for the phone pages: sign-in, the queue, and one task. Everything shown is escaped here."""
from __future__ import annotations
import csv, io, json, re
from datetime import datetime
from html import escape as e
from pathlib import Path
from urllib.parse import quote
from . import artifacts, attachments, db, diagnostics, md

CSS = Path(__file__).with_name("ui.css").read_text(encoding="utf-8")
JS = Path(__file__).with_name("ui.js").read_text(encoding="utf-8")

# Small line icons keep the web UI self-contained on an offline LAN.
ICONS = {
    "folder": "M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z M3 10h18",
    "download": "M12 3v12m-5-5 5 5 5-5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4",
    "diff": "M9 4H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h4m6-16h4a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-4M12 3v18M5 12h4m6 0h4m-2-2v4",
    "report": "M5 2h10l4 4v16H5zM9 8h3M9 12h6M9 16h6",
    "table": "M3 4h18v16H3zM3 9h18M3 14h18M10 9v11",
    "task": "M9 5H6a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-3 M9 3h6v4H9z M8 12h8 M8 16h5",
    "settings": "M3 7h3m5 0h10M3 17h10m5 0h3 M6 7a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0 M13 17a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0",
    "history": "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v6l3 2",
    "clip": "M20 12l-8 8a6 6 0 0 1-8-9l8-8a4 4 0 1 1 6 6l-8 8a2 2 0 0 1-3-3l8-8",
    "file": "M5 2h9l5 5v15H5zM14 2v6h5M8 13h8m-8 4h6",
    "open": "M7 17 18 6M7 6h11v11",
    "note": "M21 11.5a9 9 0 0 1-12 8.6L3 22l1.6-5.6A9 9 0 1 1 21 11.5Z M8 11h8m-4-4v8",
    "play": "M6 4v16l13-8z",
    "result": "M8 12l3 3 6-6M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0",
}

def icon(name: str) -> str:
    return ('<svg class=ico viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="{ICONS[name]}"/></svg>')

def navigation(section: str, readonly: bool) -> str:
    links = [("/dashboard", "Dashboard"), ("/workflow", "Workflow")]
    if not readonly:
        links.insert(0, ("/", "Queue"))
    tabs = "".join(f'<a{" aria-current=page" if section == label else ""} href={url}>{label}</a>'
                   for url, label in links)
    new = "" if readonly else "<a class=create href=/#new-task>New task</a>"
    return ('<header class=site><nav class=nav aria-label="Main">'
            '<a class=brand href=/><img src=/icon.png width=34 height=34 alt="">Night Elves</a>'
            f'<div class=links>{tabs}</div>{new}</nav></header>')

def page(title: str, body: str, msg: str | None = None, *, section="", readonly=False) -> str:
    flash = f'<div class=msg role=status>{e(msg)}</div>' if msg else ""
    nav = navigation(section, readonly) if section else ""
    script = f"<script>{JS}</script>" if section in ("Queue", "Dashboard") else ""
    return ('<!doctype html><html lang=en><head><meta charset=utf-8>'
            '<meta name=viewport content="width=device-width,initial-scale=1">'
            '<meta name=apple-mobile-web-app-title content="Elves">'
            '<link rel=apple-touch-icon href=/apple-touch-icon.png><link rel=icon href=/icon.png>'
            f'<title>{e(title)} · Night Elves</title><style>{CSS}</style></head>'
            f'<body>{nav}<main>{flash}{body}</main>{script}</body></html>')

def sign_in(error=None, *, view=False, github=False):
    label = "View token" if view else "Token"
    help_text = ("The view token gives read-only access. Use the main site to manage tasks." if view
                 else "This browser stays signed in for a year. Changing the token signs everyone out.")
    err = f'<p class=err role=alert>{e(error)}</p>' if error else ""
    return page("Sign in", f"""<div class=auth><section class=card>
<h1 class=brand><img src=/icon.png width=38 height=38 alt="">Night Elves</h1>{err}
<form method=post action=/login>
{'<input type=hidden name=next value=/github>' if github else ''}
<label for=token>{label} (ELVES_{'VIEW_' if view else ''}TOKEN on the Studio)</label>
<input id=token name=token type=password autocomplete=current-password required autofocus>
<button>Sign in</button></form><p class=mute>{help_text}</p></section></div>""")

def local(utc_iso: str) -> datetime:
    return datetime.fromisoformat(utc_iso.replace("Z", "+00:00")).astimezone()

def when_text(t) -> str:
    if t["status"] == "queued":
        if t["override_hours"]:
            return "due now · hours overridden"
        return f"at {local(t['run_after']):%a %H:%M}" if t["run_after"] else "tonight"
    return f"{local(t['updated_at']):%a %H:%M}"

def login(error: str | None = None) -> str:
    return sign_in(error)

def github_setup(owner, *, manifest=None, state="", slug="", installed=None, error=""):
    title = "GitHub publishing"
    body = f"""<div class=heading><h1>{title}</h1></div><section class="card github">
<h2>{e(owner)}</h2><p>Night Elves publishes only to an approved repository and branch
after a successful check and an independent review. The key stays on this Studio.</p>"""
    if manifest:
        body += f"""<h2>1. Create a private App</h2>
<p>Sign in as <b>{e(owner)}</b> on GitHub. Approve the suggested name and write access to
Contents and Workflows. Stay in this browser until GitHub returns you here for installation.</p>
<form method=post action="https://github.com/settings/apps/new?state={e(state)}">
<input type=hidden name=manifest value="{e(json.dumps(manifest))}">
<button>Create GitHub App</button></form>"""
    elif installed:
        selection = "All repositories" if installed.get("repository_selection") == "all" else "Selected repositories"
        body += f"""<h2>Connected · {e(slug)}</h2><p>{selection} · Contents and Workflows write access</p>
<a href="https://github.com/settings/installations/{int(installed['id'])}">Manage access on GitHub</a>
<p><a href="/#new-task">Create a task</a></p>"""
    elif slug:
        body += f"""<h2>2. Install the App</h2><p>Choose {e(owner)}. Select All repositories to include
future repositories, or choose specific ones. You can change this selection later on GitHub.</p>
<a class=button href="https://github.com/apps/{e(slug)}/installations/new">Install {e(slug)}</a>
<p><a href="/github">Check installation</a></p>"""
    else:
        body += '<p><a href="/github">Continue to GitHub publishing</a></p>'
    return page(title, body + "</section>", error, section="Queue")

TIER_HELP = {
    "auto": "Night Elves chooses an agent, a research model or a written answer based on the task.",
    "local": "Use only local models on the Studio. Images and PDFs need a vision model.",
    "frontier": "Claude handles the task overnight, subject to the spending limit.",
    "agent": "A sandboxed agent runs tools, writes files and checks its work. Priority 1–3 may use a hosted agent.",
}
TIER_OPTS = tuple(TIER_HELP)
_TIER_JS = ("var h={" + ",".join(f"{t}:{json.dumps(v)}" for t, v in TIER_HELP.items()) + "};"
            "document.getElementById('tierhelp').textContent=h[this.value]")

def tier_select(current="auto") -> str:
    tip = e("\n".join(f"{t}: {v}" for t, v in TIER_HELP.items()))
    return (f'<select name=tier id=tier title="{tip}" aria-describedby=tierhelp onchange="{e(_TIER_JS)}">'
            + "".join(f"<option{' selected' if t == current else ''} title=\"{e(TIER_HELP[t])}\">{t}"
                      for t in TIER_OPTS) + "</select>")

def tier_help(current="auto") -> str:
    return f"<p class=hint id=tierhelp>{e(TIER_HELP.get(current, ''))}</p>"

def text_field(name, label, value="", *, placeholder="", rows=3, cap=12, required=False):
    """Grow with the text. Without JS, rows and the native resize handle still work."""
    return (f'<div><div class=fieldhead><label for={name}>{label}</label></div>'
            f'<textarea id={name} name={name} rows={rows} data-lines={cap}'
            f' placeholder="{e(placeholder)}"{" required" if required else ""}>{e(value or "")}</textarea></div>')

def settings(t=None):
    tier, priority, at = "auto", 5, ""
    if t is not None:
        tier, priority = t["tier"], t["priority"]
        if t["run_after"]:
            at = f"{local(t['run_after']):%Y-%m-%d %H:%M}"
    compact = t is None
    clock = f"""<div class=clock><label for=at>Run at <span class=optional>(Studio time)</span></label>
<input id=at name=at value="{e(at)}" placeholder="2pm or YYYY-MM-DD 14:00" aria-describedby=clock-hint></div>"""
    timing = f"""<fieldset id=override-option><legend class=label>When to run</legend>
<div class=timing>
<label for=nightly><input type=radio name=schedule id=nightly value=nightly checked>Nightly</label>
<label for=schedule-at><input type=radio name=schedule id=schedule-at value=at>Schedule</label>
<label for=override-hours><input type=radio name=schedule id=override-hours value=now>Run now</label>
</div>{clock}
<div aria-live=polite>
<p class=hint id=night-hint>Join the 1 AM nightly queue (Studio time).</p>
<p class=hint id=clock-hint>A time alone means its next occurrence. Model hours still apply.</p>
<p class=hint id=override-hint>Start as soon as the worker is free, even outside model hours. The worker checks every minute.</p>
</div></fieldset>""" if compact else (
        '<div class=clock-note><p class=hint id=clock-hint>Leave blank for the 1 AM nightly queue. '
        'A time alone means its next occurrence on the Studio.</p></div>')
    return f"""<div><div class={'two' if compact else 'settings'}>
<div><label for=tier>Tier</label>{tier_select(tier)}</div>
<div><label for=priority>Priority <span class=optional>(1 first)</span></label>
<input id=priority name=priority type=number min=1 max=9 value={priority} required></div>
{'' if compact else clock}</div>{tier_help(tier)}</div>
{timing}"""

def push_field(lan=False, site="", app=False, tid=None, *, automatic=False, target="", local=False):
    if lan:
        path = f"/t/{tid}" if tid else "/#new-task"
        where = f'<a href="{e(site.rstrip("/") + path)}">the main site</a>' if site else "the main site"
        return f'<p class=hint>Open {where} to authorize a GitHub push.</p>'
    lookup = ""
    status = ""
    if app:
        hint = ('Auto and Agent recognize “Push to owner/repo”. A link alone keeps work local.' if automatic else
                'Include one repository in the prompt to find its default branch.')
        status = f'<span class=hint role=status id=push-status>{hint}</span>'
        lookup = ('<button type=button class=quiet id=suggest-push>Use default branch</button>'
                  + ('' if automatic else ' <a href=/github>GitHub App settings</a>'))
    choice = ""
    if automatic:
        help_text = ("Edit the destination to override the prompt. A saved destination carries over to retries. "
                     "Pushes require tests and independent review.")
        choice = ('<input type=hidden name=push_options value=1>'
                  '<label><input type=checkbox name=keep_local id=keep-local value=1'
                  + (' checked' if local else '') + '> Keep local · skip GitHub publishing</label>')
    elif tid:
        help_text = ("Saving an agent task with a target authorizes one push. "
                     "Saving with a blank field clears permission.")
    else:
        help_text = "Enter a target to authorize one push for an agent task. Leave blank to keep changes local."
    return f"""<details class=permit{' open' if target or local else ''}><summary>{'GitHub destination' if automatic else 'Authorize a GitHub push'}{status}</summary>
<label for=push_target>Repository and branch</label>
<input id=push_target name=push_target value="{e(target or '')}" placeholder="owner/repo@branch" autocomplete=off aria-describedby=target-help>
<p class=hint id=target-help>{help_text}</p>{lookup}{choice}</details>"""

def duration(secs) -> str:
    if secs is None:
        return ""
    s = int(round(secs))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"

def tokens(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 10**6 else f"{n / 1e3:.1f}k" if n >= 10**4 else f"{n:,}"

def cost(u) -> str:
    """What the work cost: API credit billed, plus what subscription or flat-rate runs would
    have cost at API prices. Local models cost nothing."""
    parts = []
    if u["usd"] >= 0.005:
        parts.append(f"${u['usd']:.2f} API credit")
    if u["est"] - u["usd"] >= 0.005:
        parts.append(f"${u['est'] - u['usd']:.2f} unbilled (a subscription run, at API prices)")
    return " + ".join(parts) or "$0 (local)"

def usage_line(t, u, short=False) -> str:
    """Time, tokens and cost for a finished task; "" when nothing was recorded."""
    took = duration(t["secs"] if "secs" in t.keys() else None)
    if short:
        bits = [took] if took else []
        if u and u["in"] + u["out"]:
            bits.append(f"{tokens(u['in'] + u['out'])} tok")
        if u and u["est"] >= 0.005:
            bits.append(f"${u['est']:.2f}" + ("" if u["usd"] >= 0.005 else " est"))
        return " · ".join(bits)
    if not took and not u:
        return ""
    bits = [f"<b>Time</b> {e(took or 'not recorded')}"]
    if u:
        bits.append(f"<b>Tokens</b> {u['in'] + u['out']:,} ({u['in']:,} in, {u['out']:,} out)")
        bits.append(f"<b>Cost</b> {e(cost(u))}")
        by = "; ".join(f"{e(b)} {tokens(v['in'] + v['out'])} tok"
                       + (f" ${v['est']:.2f}" if v["est"] >= 0.005 else "")
                       for b, v in u["by"].items())
        return (f"<p class=use>{' · '.join(bits)}</p><p class=use>By model: {by}</p>")
    return f"<p class=use>{' · '.join(bits)}</p>"

def home(rows, msg: str | None = None, usage=None, q: str = "", found=None, archived=None,
         *, lan: bool = False, site="", app=False, trusted=False, automatic=False, phone_check=False) -> str:
    """found: [(task, snippet)] for the search q. archived: the archived tasks, when asked for."""
    waiting = sorted((t for t in rows if t["status"] == "queued"),
                     key=lambda t: (not t["override_hours"], t["run_after"] is None,
                                    t["run_after"] or "", t["priority"], t["id"]))
    running = [t for t in rows if t["status"] in db.ACTIVE]
    recent = [t for t in rows if t["status"] not in ("queued", *db.ACTIVE)
              and not t["archived"]][:30]
    usage = usage or {}
    def section(name, items, empty, act=None, snippets=None):
        inner = "".join(row(t, usage.get(t["id"]), act, (snippets or {}).get(t["id"]))
                        for t in items) or f'<div class="row mute">{empty}</div>'
        return f"<h2>{name} <span class=count>{len(items)}</span></h2><div class='card list'>{inner}</div>"
    extra = ""
    if found is not None:
        extra += section(f"Matches for “{e(q)}”", [t for t, _ in found],
                         "No task's prompt or result has those words.",
                         "use", {t["id"]: s for t, s in found})
        extra += ('<p class=hint>Use adds a task\'s number to “Use results of tasks” for the '
                  'task you are writing. <a href=/>Clear search</a></p>')
    if archived is not None:
        extra += section("Archived", archived, "Nothing archived.", "unarchive")
        extra += "<p class=hint><a href=/>Hide archived</a></p>"
    access = ("<p class=access>LAN · Owned repository pushes enabled</p>" if lan and automatic else
              "<p class=access>LAN · Full control except GitHub publishing</p>" if lan else
              "<p class=access>Trusted Tailscale device</p>" if trusted else
              "<form method=post action=/logout><button class='quiet mini'>Sign out</button></form>")
    if phone_check and trusted:
        access += '<span hidden id=phone-check></span>'
    return page("Queue", f"""<div class=heading><h1>Queue</h1>{access}</div>
<div class=home><details class=card id=new-task open>
<summary>{icon('task')}New task</summary>
<form method=post action=/tasks class=fields enctype=multipart/form-data>
{text_field('prompt','Prompt',placeholder='What should the elves do?',required=True,rows=4,cap=10)}
{push_field(lan and not automatic, site, app, automatic=automatic)}
{text_field('criteria','Done when',placeholder='How should the result be checked?',rows=2,cap=6)}
{settings()}
<div><label for=from>Use results from earlier tasks</label>
<input name=from id=from placeholder="Task numbers, e.g. 9, 12"></div>
<div><label for=files>Attachments <span class=optional>(up to {attachments.MAX_FILES})</span></label>
<input id=files name=files type=file multiple>
<p class=hint>Use the agent tier for large files and archives. Images and PDFs need a vision model.</p></div>
<button>Queue task</button></form></details>
<div class=queue>
<form method=get action=/ class=search role=search>
<input name=q type=search value="{e(q)}" placeholder="Search prompts and results" aria-label="Search past results">
<button class=quiet>Search</button></form>
{extra}
{section("Running", running, "Nothing running.") if running else ""}
{section("Waiting", waiting, "The queue is empty.")}
{section("Recent", recent, "Nothing yet.", "archive")}
{"" if archived is not None else "<div class=split><a href=/?archived=1>Show archived tasks</a></div>"}
</div></div>""", msg, section="Queue")

_USE_JS = ("document.getElementById('new-task').open=true;var f=document.getElementById('from'),v=f.value.split(/[^0-9]+/).filter(Boolean);"
           "if(v.indexOf('%d')<0)v.push('%d');f.value=v.join(', ');"
           "f.scrollIntoView({block:'center'});this.textContent='Added'")

def row(t, u=None, act: str | None = None, snippet: str | None = None) -> str:
    """act: "archive", "unarchive" or "use" puts that button on the row, where the task allows
    it. Use adds the task's number to the form's "Use results of tasks" box."""
    pri = f" · p{t['priority']}" if t["priority"] != 5 else ""
    n = len(attachments.files(t))
    pri += f" · {n} file{'s' if n > 1 else ''}" if n else ""
    if t["status"] in ("done", "failed") and (use := usage_line(t, u, short=True)):
        pri += f" · {use}"
    arch = "<span class='pill cancelled'>archived</span>" if t["archived"] else ""
    summary = ' '.join(t['prompt'].split())
    if len(summary) > 140:
        summary = summary[:140].rsplit(' ', 1)[0] + '…'
    snip = f"<div class=snip>{e(snippet)}</div>" if snippet else ""
    inner = (f"<div class=top><b>#{t['id']}</b>"
             f"<span class='pill {e(t['status'])}'>{e(t['status'])}</span>{arch}"
             f"<span>{e(t['tier'])}{pri} · {e(when_text(t))}</span></div>"
             f"<div class=txt>{e(summary)}</div>{snip}")
    if act == "use" and t["result_path"]:
        return (f"<div class='row act'><a href=/t/{t['id']}>{inner}</a>"
                f"<button type=button class='quiet mini' aria-label='Use the result of #{t['id']}' "
                f"onclick=\"{e(_USE_JS % (t['id'], t['id']))}\">Use</button></div>")
    if act not in ("archive", "unarchive") or (act == "archive" and t["status"]
                                               not in ("done", "failed", "cancelled")):
        return f"<a class=row href=/t/{t['id']}>{inner}</a>"
    back = "home" if act == "archive" else "archived"
    return (f"<div class='row act'><a href=/t/{t['id']}>{inner}</a>"
            f"<form method=post action=/tasks/{t['id']}><input type=hidden name=action value={act}>"
            f"<input type=hidden name=back value={back}>"
            f"<button class='quiet mini' aria-label='{act.capitalize()} #{t['id']}'>"
            f"{act.capitalize()}</button></form></div>")

def run_record(t, detail: dict) -> str:
    """The record of a task's runs: each model call, the reviewer's or check's feedback, the
    manager's plan and the log lines that name the task. The long ones fold away."""
    out = f"<section class='card history'><h2>{icon('history')}Run record</h2>"
    if calls := detail.get("calls"):
        rows = []
        for c in calls:
            est = c["est_usd"] if c["est_usd"] is not None else c["usd"]
            price = (f"${c['usd']:.2f} billed" if c["usd"] >= 0.005
                     else f"${est:.2f} unbilled" if est and est >= 0.005 else "")
            took = duration(c["secs"])
            rows.append(f"<li><div class=l1><div><b>{e(c['backend'])}</b> {e(c['role'] or '')}</div>"
                        f"<span>{e(price)}</span></div><div class=l2>{local(c['ts']):%a %b %d %H:%M}"
                        + (f", {e(took)}" if took else "")
                        + f", {tokens(c['tokens_in'])} tokens in, {tokens(c['tokens_out'])} out</div></li>")
        out += (f"<ul class=calls aria-label='Model calls'>{''.join(rows)}</ul>"
                "<p class=hint>Oldest first. Unbilled amounts are estimates for subscription runs.</p>")
    else:
        if t["status"] in db.ACTIVE:
            title, note = "In progress", "Model calls appear here as each step finishes."
        elif t["status"] == "queued":
            title, note = "Waiting to start", "Model calls and logs will appear here."
        else:
            title, note = "No calls recorded", "No model activity is available for this task."
        out += f"<div class=stage><div><b>{title}</b><small>{note}</small></div></div>"
    if t["feedback"]:
        out += ("<details class=fold id=feedback open><summary>Feedback on the last attempt</summary>"
                f"<div class='md feedback'>{md.render(t['feedback'])}</div></details>")
    if detail.get("plan"):
        out += f"<details class=fold><summary>The manager's plan</summary><pre>{e(detail['plan'])}</pre></details>"
    log = detail.get("log") or []
    if log:
        out += (f"<details class=fold><summary>Log lines for this task ({len(log)})</summary>"
                f"<pre class=log>{e(chr(10).join(log))}</pre></details>")
    return out + "</section>"

def guide_block(g: dict | None) -> str:
    """What a Guide / fix has found so far (see guide.py)."""
    if not g:
        return ""
    who = e(g.get("backend") or "the guide")
    if g["state"] == "pending":
        return (f"<p class=msg role=status>{who} is reading this run. The guide appears here when "
                "it is ready. Refresh pauses while you edit.</p>")
    if g["state"] == "failed":
        return (f"<p class=alert role=alert>The guide could not be written ({who}): "
                f"{e(g.get('error') or 'no reason given')}</p>")
    return (f"<div class=guide><p><b>Guide from {who}</b></p><p>{e(g.get('diagnosis') or '')}</p>"
            + ("<p class=mute>Its suggested instructions are in the box below. Change them as you "
               "like before sending.</p>" if g.get("instructions")
               else "<p class=mute>It suggested no further instructions.</p>") + "</div>")

def artifact_actions(tid, listing):
    base = f"/t/{tid}/artifacts"
    buttons = []
    if listing.git:
        buttons.append(f'<a class=tool href="{base}/diff">{icon("diff")}View diff</a>')
    if listing.files and not listing.limited and listing.size <= artifacts.MAX_ZIP:
        buttons.append(f'<a class="tool primary" href="{base}/workspace.zip" download>'
                       f'{icon("download")}Download ZIP</a>')
    return f'<div class=btns>{"".join(buttons)}</div>'


def file_row(tid, f):
    base = f"/t/{tid}/artifacts"
    href = f"{base}/file/{quote(f.name)}"
    view = ""
    if f.suffix in artifacts.TEXT:
        view = f"{base}/preview/{quote(f.name)}"
    elif f.suffix in artifacts.IMAGES and f.size <= artifacts.MAX_IMAGE:
        view = f"/t/{tid}/w/{quote(f.name)}"
    directory, _, name = f.name.rpartition("/")
    kind = ("report" if f.suffix in artifacts.MARKDOWN else
            "table" if f.suffix in (".csv", ".tsv") else "file")
    sub = (e(directory) + " · " if directory else "") + attachments.size_label(f.size)
    preview_link = f'<a class=peek href="{view}" aria-label="Preview {e(f.name)}">Preview</a>' if view else ""
    return (f'<li><a class=filelink href="{view or href}"><i class="filetype {kind}">{icon(kind)}</i>'
            f'<span>{e(name)}<small>{sub}</small></span></a>{preview_link}'
            f'<a class=save href="{href}" title="Download {e(name)}" aria-label="Download {e(f.name)}"'
            f' download>{icon("download")}</a></li>')


def file_panel(tid, listing, query=None):
    base = f"/t/{tid}/artifacts"
    all_files = query is not None
    files = listing.files
    n = len(files)
    top = (f'<div class=art-head><div><h2>{icon("folder")}Artifacts <span class=count>{n}</span></h2>'
           f'<p class=hint>{attachments.size_label(listing.size)} · Workspace files</p></div>'
           f'{artifact_actions(tid, listing)}</div>')
    if listing.limited:
        top += '<p class=hint>Partial listing. Open the workspace on the worker for all files.</p>'
    elif listing.size > artifacts.MAX_ZIP:
        top += '<p class=hint>Over 2 GB. Download files individually.</p>'
    foot = ""
    if all_files:
        q = query.get("q", [""])[0].strip()[:150]
        top += (f'<form class=search method=get action="{base}"><input type=search name=q value="{e(q)}" '
                'aria-label="Filter files by name or folder" placeholder="File name or folder">'
                '<button class=quiet>Search</button></form>')
        if q:
            files = [f for f in files if q.casefold() in f.name.casefold()]
            top += f'<p class=hint>{len(files)} matches · <a href="{base}">Clear search</a></p>'
        start = query.get("start", [""])[0]
        start = int(start) if re.fullmatch("[0-9]{1,5}", start) else 0
        limit = 100
        links = [f'<a href="{base}?q={quote(q)}&amp;start={i}">{text}</a>'
                 for i, text in ((max(0, start-limit), "← Previous"), (start+limit, "Next →"))
                 if 0 <= i < len(files) and i != start]
        foot = f'<div class=split>{"".join(links)}</div>' if links else ""
    else:
        start, limit = 0, 5
        if n > limit:
            foot = f'<a class=all-files href="{base}">View all {n} files {icon("open")}</a>'
    rows = "".join(file_row(tid, f) for f in files[start:start+limit])
    content = f'<ul class=art-files>{rows}</ul>' if rows else '<p class=mute>No files to show.</p>'
    return f'<section class="card artifacts" id=artifacts>{top}{content}{foot}</section>'


def artifact_page(tid, title, body):
    return page(f"{title} · Task #{tid}", f'<div class=artifact-page>'
                f'<a class=back href="/t/{tid}#artifacts">← Task #{tid}</a>{body}</div>', section="Queue")


def export_notice(tid, message):
    return artifact_page(tid, "Artifacts", f'<p class=msg>{e(message)}</p>')


def artifact_index(tid, listing, query):
    return artifact_page(tid, "Artifacts", file_panel(tid, listing, query))


def preview(tid, f, data):
    text = data.decode("utf-8-sig", errors="replace")
    short = len(data) < f.size
    if f.suffix in artifacts.MARKDOWN:
        try:
            body = md.render(text)
        except (RecursionError, ValueError, IndexError):
            body = f"<pre>{e(text)}</pre>"
    elif f.suffix in (".csv", ".tsv"):
        rows = []
        try:
            for i, row in enumerate(csv.reader(io.StringIO(text), delimiter="," if f.suffix == ".csv" else "\t")):
                if i >= 201:
                    short = True
                    break
                tag = "th" if i == 0 else "td"
                short |= len(row) > 50
                cells = "".join(f"<{tag}>{e(cell)}</{tag}>" for cell in row[:50])
                rows.append(f"<tr>{cells}</tr>")
            body = ('<p class=scroll-tip>Scroll the table to see more columns and rows.</p>'
                    '<div class="tbl data-grid" tabindex=0><table>' + "".join(rows) + '</table></div>')
        except csv.Error:
            body = f"<pre>{e(text)}</pre>"
    else:
        body = f"<pre><code>{e(text)}</code></pre>"
    note = "<p class=msg>Preview shortened. Download the file for the full content.</p>" if short else ""
    return artifact_page(tid, f.name, f"""<div class=heading><div><h1>{e(f.name)}</h1>
<p>Preview · {attachments.size_label(f.size)}</p></div>
<a class="tool primary" href="/t/{tid}/artifacts/file/{quote(f.name)}" download>{icon('download')}Download</a></div>
{note}<article class="card md preview">{body}</article>""")


def diff_page(tid, base, head, patch):
    if not patch:
        return export_notice(tid, "No changes to display for the committed workspace files.")
    groups = re.split(r"(?m)(?=^diff --git )", patch.decode("utf-8", errors="replace"))[1:]
    panels = []
    for group in groups:
        lines = group.rstrip("\n").split("\n")
        name = lines[0].partition(" b/")[2] or lines[0][11:]
        counts = {"+": 0, "-": 0}
        output = []
        hunk = False
        for line in lines[1:]:
            if line == "GIT binary patch":
                output.append('<span class=meta>Binary content included in the patch.</span>')
                break
            if line.startswith("@@"):
                hunk = True
            if not hunk and line.startswith(("index ", "--- ", "+++ ")):
                continue
            style = "meta" if not hunk or line.startswith("@@") else "plain"
            if hunk and line[:1] in counts:
                counts[line[0]] += 1
                style = "plus" if line[0] == "+" else "minus"
            output.append(f'<span class={style}>{e(line)}</span>')
        panels.append(f'<details class="card patch"{" open" if not panels else ""}>'
                      f'<summary><span>{e(name)}</span><b class=plus>+{counts["+"]}</b>'
                      f'<b class=minus>−{counts["-"]}</b></summary>'
                      f'<pre tabindex=0>{"".join(output)}</pre></details>')
    title = f"""<div class=heading><div><h1>Code diff</h1>
<p>{len(groups)} changed file{'s' if len(groups) != 1 else ''} · {e(base)} → {e(head)}</p></div>
<div class=btns><button type=button class=quiet id=toggle-diffs hidden>Expand all</button>
<a class="tool primary" href="/t/{tid}/artifacts/changes.patch" download>{icon("download")}Download patch</a></div></div>"""
    return artifact_page(tid, "Code diff", title + '<div class=patches>' + "".join(panels) + "</div>")


def task(t, result: str | None, msg: str | None = None, raw: bool = False, shots=(),
         usage=None, detail: dict | None = None, guide: dict | None = None,
         readonly: bool = False, elsewhere: str = "", listing=None, lan=False, site="", app=False,
         automatic=False) -> str:
    """One task: what it is, what to do with it, how its runs went, and its result. On a wide
    screen the attachments, run record and follow-up actions sit to the right of the task.
    On smaller screens those sections follow the result.

    detail: {"calls", "log", "plan"} for the run record. guide: the task's Guide / fix, if one
    was asked for. readonly: the page the view-only listener serves, with nothing to press and
    no files; elsewhere is the full site's address, to point to."""
    tid, status = t["id"], t["status"]
    job = t["tier"] == "job"
    repair = t["source"] == db.REPAIR
    release = (detail or {}).get("release")
    keys = t.keys()
    publication = t["publish_state"] if "publish_state" in keys else None
    if lan and (t["push_target"] or publication or t["push_mode"] == "standing"):
        readonly, elsewhere = True, site

    def button(action, label, cls="", confirm=None):
        js = f" onclick=\"return confirm('{e(confirm)}')\"" if confirm else ""
        mark = icon("play") if action == "now" else ""
        return (f"<form method=post action=/tasks/{tid}><input type=hidden name=action value={action}>"
                f"<button class='{cls}'{js}>{mark}{e(label)}</button></form>")

    acts = []
    if not readonly:
        if status == "queued" and not job:
            if not t["override_hours"]:
                acts.append(button("now", "Run now"))
        if status in ("failed", "cancelled", "done") and not job and t["source"] != db.UI_REPAIR and not (release and status == "done"):
            acts.append(button("retry", "Run again" if status == "done" else "Put back in the queue"))
        if t["archived"]:
            acts.append(button("unarchive", "Unarchive", "quiet"))
        elif status in ("done", "failed", "cancelled"):
            acts.append(button("archive", "Archive", "quiet"))
        if status in ("queued", "failed") and not job:
            acts.append(button("cancel", "Cancel task", "danger", f"Cancel #{tid}?"))
        if job and status == "queued":
            acts.append(button("cancel", "Skip this night", "danger", f"Skip job #{tid} for this date?"))
        if status in db.ACTIVE:
            acts.append("<p class=mute>Editing is locked during a run.</p>")
    sources = {"cli": "CLI", "web": "Web", "sms": "SMS"}
    facts = [("Tier", t["tier"].capitalize()), ("Priority", t["priority"]),
             ("Source", sources.get(t["source"], t["source"])),
             ("Added", f"{local(t['created_at']):%a %b %d %H:%M}")]
    if status == "queued":
        schedule = f"{local(t['run_after']):%a %b %d %H:%M}" if t["run_after"] else "Nightly run"
        facts.append(("Scheduled", "Next available worker" if t["override_hours"] else schedule))
    if t["backend"]:
        facts.append(("Last backend" if status == "queued" else "Backend", t["backend"]))
    if "needs" in keys and t["needs"]:
        facts.append(("Sized up as", t["needs"]))
    if t["attempts"]:
        facts.append(("Failed attempts", t["attempts"]))
    if "timeouts" in keys and t["timeouts"]:
        facts.append(("Ran out of time", f"{t['timeouts']}x"))
    if t["archived"]:
        facts.append(("Kept", "archived"))
    if "studio_service" in keys and t["studio_service"]:
        facts.append(("Studio service", t["studio_service"]))
    head = (f"<div class=th><h1>Task #{tid} <span class='pill {e(status)}'>{e(status)}</span></h1>"
            f"<div class=acts>{''.join(acts)}</div></div><dl class=facts>"
            + "".join(f"<div><dt>{e(k)}</dt><dd>{e(str(v))}</dd></div>" for k, v in facts) + "</dl>")
    if status not in ("queued", *db.ACTIVE):
        head += f"<div class=stats>{usage_line(t, usage)}</div>"
    notice = (detail or {}).get("window_notice")
    if status == "queued" and t["override_hours"] and not readonly:
        head += ("<p class=hint>Run now requested. Waiting for the worker. "
                 "Saving edits restores normal hours. Usage limits still apply.</p>")
    if notice and notice not in (msg or ""):
        head += f"<p class=msg>{e(notice)}</p>"
    if t["last_error"]:
        previous = status in db.ACTIVE
        error = t["last_error"]
        if detail is not None and t["feedback"] and error.startswith("not accepted: rejected by the reviewer"):
            reason = "The reviewer requested changes to the last attempt."
            if previous:
                reason += " A retry is in progress."
            body = f'{reason} <a href=#feedback>Read feedback</a>'
        else:
            label, summary = diagnostics.display(error)
            if previous:
                label = "Previous attempt" if label == "Last error" else "Previous attempt · " + label
            body = f"<strong>{label}</strong> {e(summary)}"
        head += f"<p class={'msg' if previous else 'alert'}>{body}</p>"

    # Keep previously submitted data and editable fields in one place.
    main, side = [], []
    if repair:
        parent = t["parent_id"]
        note = (f'<a href="/t/{parent}">Original soak #{parent}</a> · '
                "The host replays the failures, tests the proposed fix and repeats all 100 games.")
        download = ""
        if release:
            oid = e(release["oid"])
            note += f' Reviewed by {e(release["reviewer"])}. '
            if release["state"] == "ready":
                note += "The reviewed commit is waiting to be pushed."
            else:
                note += (f'<a href="https://github.com/jsherman999/panzer-war/commit/{oid}">{oid[:10]}</a>'
                         ' pushed to main. ')
                note += ('<a href="https://jsherman999.github.io/panzer-war/">Live game verified</a>.'
                         if release["state"] == "verified" else "Live verification is outstanding.")
        elif (detail or {}).get("auto_publish") and status != "done":
            note += " After independent approval, Night Elves will publish the fix and verify the live game."
        if status == "done":
            if not release:
                note += " Independent review passed. The patch is ready for your review and has not been published."
            if not readonly:
                download = (f'<p><a href="/t/{tid}/artifacts/file/panzer-repair.patch" download>'
                            'Download tested patch</a></p>')
        main.append(f'<section class=card><h2>Panzer War repair</h2><p>{note}</p>{download}</section>')
    if publication:
        target, oid = t["publish_target"], t["publish_oid"]
        label = {"failed": "Push failed", "retry": "Push queued", "sending": "Publishing",
                 "installing": "Pushed · checking Studio service", "service_retry": "Studio restart queued",
                 "service_failed": "Pushed · Studio service failed",
                 "verified": "GitHub and Studio verified" if t["studio_service"] else "Verified on GitHub"}[publication]
        commit = f"<code>{e(oid)}</code>"
        if publication in ("verified", "installing", "service_retry", "service_failed"):
            commit = f'<a href="https://github.com/{e(target.split("@")[0])}/commit/{e(oid)}">{commit}</a>'
        retry = ""
        if app and not readonly and status == "failed" and publication in ("failed", "service_failed"):
            retry = f"""<form method=post action=/tasks/{tid}><input type=hidden name=action value=publish>
<input type=hidden name=target value="{e(target)}"><input type=hidden name=oid value="{e(oid)}">
<p>Retry this exact reviewed commit without running the coding agent again.
<a href=/github>Check App access</a></p><button>{'Retry Studio service' if publication == 'service_failed' else 'Retry push only'}</button></form>"""
        main.append(f'<section class="card github"><h2>{label}</h2><p>{e(target)} · {commit}</p>{retry}</section>')
    if t["source"] == db.UI_REPAIR:
        main.append(f'<p class=hint>Automatic repair for <a href="/t/{t["parent_id"]}">browser soak '
                    f'#{t["parent_id"]}</a>. Requires a regression test, independent review and a fresh soak.</p>')
    if job or repair or t["source"] == db.UI_REPAIR or readonly or status not in db.EDITABLE:
        about = f'<div class=read>{e(t["prompt"])}</div>'
        if t["criteria"]:
            about += f'<div class=label>Done when</div><div class=read>{e(t["criteria"])}</div>'
        if t["push_target"] and not readonly:
            about += f"<p class=hint>Push authorized for <code>{e(t['push_target'])}</code>.</p>"
        main.append(f"""<details class=card{'' if result and status == 'done' else ' open'}>
<summary>{icon('task')}Task details</summary><div><div class=label>Prompt</div>{about}</div></details>""")
    else:
        permission = ""
        queue_push = ""
        if app and not lan and status in ("failed", "cancelled"):
            queue_push = ('<button name=queue_push value=1>Save and queue with push</button>'
                          '<button name=queue_push value=now>Run now with push</button>')
        saved = (t["push_target"] or t["publish_target"]) if automatic else None
        if saved:
            permission = (f"<p class=msg role=status>Push to <code>{e(saved)}</code>. "
                          "Run now and retries keep this destination. Select Keep local to remove it.</p>")
        elif t["push_target"]:
            action_hint = ("Run now keeps this permission." if status == "queued" else
                           "A regular requeue clears this permission.")
            permission = (f"<p class=msg role=status>Push authorized for <code>{e(t['push_target'])}</code>. "
                          f"{action_hint} To keep permission when saving edits, enter the target below.</p>")
        main.append(f"""<form class=stack method=post action=/tasks/{tid} id=edit-task>
<input type=hidden name=action value=save>
<section class=card><h2>{icon('task')}Task details</h2><div class=fields>
{text_field('prompt','Prompt',t['prompt'],rows=7,cap=16,required=True)}
{text_field('criteria','Done when',t['criteria'],placeholder='How should the result be checked?',cap=9)}
</div></section>
<section class=card><h2>{icon('settings')}Run settings</h2><div class=fields>
{settings(t)}{permission}{push_field(lan, site, app, tid, automatic=automatic, target=saved, local=t["push_mode"] == "local")}
<div class=actions><span class=hint hidden>Unsaved changes</span>
<button class=quiet type=reset hidden>Discard</button><button>Save changes</button>{queue_push}</div>
</div></section></form>""")

    if fs := attachments.files(t):
        if readonly:
            files = (f'<p class=mute>{len(fs)} attached file{"s" if len(fs) > 1 else ""}. '
                     'Open the main site to access files.</p>')
        else:
            images, links = [], []
            for i, f in enumerate(fs, 1):
                url, name = f"/t/{tid}/f/{i}", e(f["name"])
                if f["kind"] == "image":
                    images.append(f"<a href={url}><img src={url} alt='{name}' loading=lazy></a>")
                else:
                    links.append(f"<a class=filelink href={url}><i class=filetype>{icon('file')}</i>"
                                 f"<span>{name}<small>{e(f['kind'].capitalize())} · "
                                 f"{e(attachments.size_label(f.get('size')))}</small></span>{icon('open')}</a>")
            files = (f"<div class=imgs>{''.join(images)}</div>" if images else "") + "".join(links)
        side.append(f"<section class=card><h2>{icon('clip')}Attachments</h2>{files}</section>")

    if job and t["source"] == db.UI_SOAK:
        side.append("<section class=card><h2>Night Elves browser soak</h2><p>Runs at 01:00 Studio time. "
                    "A dedicated worker tests the phone interface, retries and a reviewed push to the "
                    "test repository. Skipping one night leaves later nights scheduled.</p>"
                    + (f'<p>{e(detail["phone"])}</p>' if detail and detail.get("phone") else "")
                    + ("<p>" + " · ".join(f'<a href=/t/{i}>#{i} {e(kind)} · {e(state)}</a>'
                       for i, kind, state in detail["children"]) + "</p>" if detail and detail.get("children") else "")
                    + "</section>")
    elif job:
        side.append("<section class=card><h2>Nightly job</h2><p>100 bot games at 01:00 local time. "
                    "Each night has its own result. Skipping a night leaves later nights scheduled. "
                    "The games use no model calls. Any coding repairs run as separate tasks.</p></section>")
    elif detail is not None:
        side.append(run_record(t, detail))
    if readonly:
        where = (f"<a href='{e(elsewhere.rstrip('/'))}/t/{tid}'>the main site</a>"
                 if elsewhere else "the main site")
        side.append(f"<p class=hint>Read-only access. Open {where} to change this task.</p>")
    elif not job and not repair and t["source"] != db.UI_REPAIR and status not in db.ACTIVE:
        ran = bool(result or t["last_error"] or t["feedback"])
        pending = bool(guide and guide["state"] == "pending")
        queued = status == "queued"
        again = "Add these instructions" if queued else "Resubmit with these instructions"
        ask = ("<button class=quiet name=action value=guide formnovalidate>Guide / fix</button>"
               if ran and not pending else "")
        help_ = ("Guide / fix uses a frontier model to suggest changes for you to review."
                 if ran else "Guide / fix is available after the first run.")
        side.append(f"""<details class=card{' open' if guide or status == 'failed' else ''}>
<summary>{icon('note')}{'Add instructions' if queued else 'Revise and resubmit'}</summary>
<form method=post action=/tasks/{tid} class=fields>
{guide_block(guide)}<p class=mute>Instructions are added to the saved prompt. Agent tasks continue in the same workspace.</p>
{text_field('extra','Additional instructions',(guide or {}).get('instructions'),placeholder='What should change?',rows=4,cap=10,required=True)}
<div class=btns><button name=action value=resubmit>{again}</button>{ask}</div>
<p class=help>{help_}</p></form></details>""")

    if listing and not readonly and (listing.files or listing.git or listing.limited):
        main.append(file_panel(tid, listing))

    if result is not None:
        switch = ""
        if not readonly:
            link = f"<a href=/t/{tid}>formatted</a>" if raw else f"<a href=/t/{tid}?raw=1>plain text</a>"
            switch = (f'<div class=split><span>Show as {link}</span>'
                      f'<a href="/t/{tid}/artifacts/report.md" download>{icon("download")} Run report</a></div>')
        # The generated result file repeats the task header and prompt. Only shorten
        # an exact match in formatted view. Plain text always shows the saved file.
        prefix = f"# Task {tid}\n\n{t['prompt']}\n\n"
        if t["criteria"]:
            prefix += f"Done when: {t['criteria'].strip()}\n\n"
        formatted = result.removeprefix(prefix) if result.startswith(prefix + "## ") else result
        if listing and listing.files and not raw and not readonly:
            # The structured file browser supersedes the dispatcher's flat list.
            formatted = re.sub(r"\n## Files in [^\n]+\n\n(?:- [^\n]+\n)+\n", "\n", formatted, count=1)
        shown = f"<pre>{e(result)}</pre>" if raw and not readonly else md.render(formatted)
        if status in ("queued", *db.ACTIVE):
            main.append(f"<details class=card{' open' if raw else ''}>"
                        f"<summary>{icon('history')}Previous attempt</summary>"
                        f"<div class=md>{shown}</div>{switch}</details>")
        else:
            main.append(f"<section class=card><h2>{icon('result')}Result</h2>"
                        f"<div class=md>{shown}</div>{switch}</section>")
    if (detail or {}).get("live"):  # the workflow, with the step the run is at lit
        if status in db.ACTIVE or status == "queued":
            main.insert(0, detail["live"])
        else:
            main.append(detail["live"])
    if shots and not readonly:
        main.append("<section class=card><h2>Images in the workspace</h2><div class=imgs>" + "".join(
            f"<a href=/t/{tid}/w/{e(quote(s))}><img src=/t/{tid}/w/{e(quote(s))} alt='{e(s)}' "
            f"title='{e(s)}' loading=lazy></a>" for s in shots) + "</div></section>")
    refresh = ""
    if guide and guide["state"] == "pending":
        refresh = " data-refresh=6"
    elif status in db.ACTIVE or (not notice and status == "queued" and t["run_after"] and
                                 local(t["run_after"]).timestamp() <= datetime.now().timestamp() + 60):
        refresh = " data-refresh=30"
    body = (f"<div class=task{refresh}>{head}<div class=tp><div class=stack>{''.join(main)}</div>"
            f"<aside class=stack>{''.join(side)}</aside></div></div>")
    return page(f"Task #{tid}", body, msg, section="Dashboard" if readonly else "Queue", readonly=readonly)
