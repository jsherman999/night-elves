"""Web and SMS intake, plus phone pages to see and change the queue."""
from __future__ import annotations
import email.parser, email.policy, hashlib, hmac, html, io, json, os, re, shutil, subprocess, time
from datetime import datetime
from http.cookies import SimpleCookie
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse
import ipaddress, secrets, socket, sys, threading
from . import artifacts, attachments, dash, db, github_app, guide, live, pages, policy, publish, releases, resources, when, workflow

MAX_BODY = 64 * 1024
MAX_FIELD = 1024 * 1024  # a non-file field of a multipart upload (the prompt)
CHUNK = 1024 * 1024
FILE_FIELDS = ("files", "images")  # "images" is what 0.4 Shortcuts send
BAD_TOKEN = {"error": "unauthorized", "message": "Not queued: the token was wrong"}  # Shortcuts
MAX_RESULT = 256 * 1024  # bytes of a result file shown on its page

AT = re.compile(rf"^at\s+({when.CLOCK})(?:\s*(?:cst|cdt|ct))?\s*[:,]?\s+", re.I)
FROM = re.compile(r"^from\s+(#\d+(?:\s*(?:,|and|&)\s*#\d+)*)\s*[:,]?\s+", re.I)

def parse_inline(text: str) -> tuple[str, int, str, str | None, list[int]]:
    """Phone shorthand, in any order at the start: '!' means priority 1, 'opus:' the frontier
    tier, 'agent:' the agent tier, 'at 1:30am' (a colon or am/pm is needed) not before then,
    and 'from #9' (or 'from #9, #12') attaches those tasks' results."""
    text, priority, tier, at, refs = text.strip(), 5, "auto", None, []
    while True:
        low = text.lower()
        if text.startswith("!"):
            text, priority = text[1:].lstrip(), 1
        elif low.startswith("opus:"):
            text, tier = text[5:].lstrip(), "frontier"
        elif low.startswith("agent:"):
            text, tier = text[6:].lstrip(), "agent"
        elif (m := AT.match(text)) and (m.group(3) or m.group(4)):
            text, at = text[m.end():], m.group(1).strip()
        elif m := FROM.match(text):
            text = text[m.end():]
            for n in map(int, re.findall(r"\d+", m.group(1))):
                if n not in refs:
                    refs.append(n)
        else:
            return text, priority, tier, at, refs

def run_after(at: str | None) -> str | None:
    return db.iso(when.parse_at(at, datetime.now().astimezone())) if at else None

def queued_msg(tid: int, after: str | None, uploads: int = 0, refs=()) -> str:
    parts = [f"{uploads} file{'s' if uploads > 1 else ''}"] if uploads else []
    if refs:
        parts.append(f"the result{'s' if len(refs) > 1 else ''} of "
                     + ", ".join(f"#{r}" for r in refs))
    return (f"Queued #{tid}" + (f" for {when.label(after)}" if after else "")
            + (" with " + " and ".join(parts) if parts else ""))

def queue(cfg: dict, conn, text: str, staged, refs, **kw) -> tuple[int, int]:
    """Queue from the web or SMS: uploads (if staged) plus earlier tasks' results.
    Returns (id, uploads kept)."""
    st = staged if staged is not None else attachments.Staged(cfg)
    try:
        tid, nfiles = attachments.queue(cfg, conn, text, st, refs, **kw)
    finally:
        if staged is None:
            st.discard()
    return tid, nfiles - len(refs)

COOKIE = "elves"
TASK_PATH = re.compile(r"^/(t|tasks)/(\d+)$")
FILE_PATH = re.compile(r"^/(t|tasks)/(\d+)/f/(\d+)$")
ARTIFACT_PATH = re.compile(r"^/t/([0-9]{1,18})/artifacts(?:/(.*))?$")
WORK_PATH = re.compile(r"^/t/(\d+)/w/(.+)$")  # an image an agent saved in its workspace
LIVE_PATH = re.compile(r"^/t/(\d+)/live$")  # where a run is, and its session log so far

def read_multipart(rfile, length: int, boundary: str, new_file, parts: list | None = None) -> dict:
    """Stream a multipart/form-data body. File parts are written straight to the paths
    new_file(filename) returns, so a big upload never sits in memory; other fields come back
    as strings. With `parts`, a short description of each part is appended to it for the log."""
    if not boundary:
        raise ValueError("multipart body without a boundary")
    delim = b"--" + boundary.encode("latin-1")
    sep = b"\r\n" + delim
    buf, left, fields = b"", length, {}
    def fill() -> bool:
        nonlocal buf, left
        if left <= 0:
            return False
        data = rfile.read(min(CHUNK, left))
        if not data:
            raise ValueError("the upload ended early")
        left -= len(data)
        buf += data
        return True
    while (i := buf.find(delim)) < 0:
        if len(buf) > 65536 or not fill():
            raise ValueError("bad multipart body")
    buf = buf[i + len(delim):]
    while True:
        while len(buf) < 2 and fill():
            pass
        if buf.startswith(b"--"):
            return fields
        if not buf.startswith(b"\r\n"):
            raise ValueError("bad multipart body")
        buf = buf[2:]
        while (h := buf.find(b"\r\n\r\n")) < 0:
            if len(buf) > 16384 or not fill():
                raise ValueError("bad multipart headers")
        head = email.parser.BytesHeaderParser(policy=email.policy.HTTP).parsebytes(buf[:h + 4])
        buf = buf[h + 4:]
        name = head.get_param("name", header="content-disposition")
        filename = head.get_filename()
        is_file = filename is not None or name in FILE_FIELDS
        with (open(new_file(filename), "wb") if is_file else io.BytesIO()) as out:
            while (j := buf.find(sep)) < 0:
                keep = len(sep) - 1
                if len(buf) > keep:
                    out.write(buf[:-keep])
                    buf = buf[-keep:]
                if not is_file and out.tell() > MAX_FIELD:
                    raise ValueError(f"field {name!r} is too long")
                if not fill():
                    raise ValueError("the upload ended early")
            out.write(buf[:j])
            buf = buf[j + len(sep):]
            if parts is not None:
                parts.append(f"{name}({'file ' + repr(filename) if filename is not None else 'field'}"
                             f" {head.get_content_type()} {out.tell()}B)")
            if not is_file and name:
                fields[name] = out.getvalue().decode(errors="replace")
HTML = "text/html; charset=utf-8"
ICON = Path(__file__).with_name("icon.png")  # source: assets/icon.svg
ICON_PATHS = {"/icon.png", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico"}
CSP = ("default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
       "form-action 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")

def result_text(cfg: dict, t) -> str | None:
    """A task's result file, as much of it as a page shows; None when there isn't one."""
    if not t["result_path"]:
        return None
    results = Path(cfg["paths"]["results"]).expanduser().resolve()
    p = Path(t["result_path"]).resolve()
    if not p.is_relative_to(results) or not p.is_file():
        return None
    with open(p, errors="replace") as f:
        text = f.read(MAX_RESULT + 1)
    return text[:MAX_RESULT] + ("\n\n[cut short; the rest is in the file]"
                                if len(text) > MAX_RESULT else "")

def agent_window_notice(cfg: dict, task, now: datetime) -> str:
    """Explain when an otherwise due agent task must wait for an execution window.

    Check all configured choices. An open window does not guarantee remaining quota.
    """
    if (task["tier"] != "agent" or task["status"] != "queued" or task["pending_review"]
            or ("publish_state" in task.keys() and task["publish_state"] in ("retry", "service_retry"))
            or task["override_hours"] or not task["run_after"] or task["run_after"] > db.iso(now)):
        return ""
    for offset in range(24):
        hour = (now.hour + offset) % 24
        def in_hours(name):
            c = cfg["backends"].get(name)
            return bool(c and c.get("enabled", True) and policy.in_window(c.get("window"), hour))
        route = policy.agent_route(task, cfg, in_hours)
        if route:
            if not offset:
                return ""
            return (f"Waiting for {route.executor}. Its next run window opens at {hour:02d}:00 "
                    "on the Studio. Choose Run now to start outside this window.")
    return ""

def task_detail(cfg: dict, conn, task) -> dict:
    """What a task's page shows about its runs: ledger lines, log lines, the manager's plan."""
    tid = task["id"]
    plan = Path(cfg["paths"]["work"]) / f"{tid}.plan.md"
    try:
        text = plan.read_text(errors="replace").partition("\n")[2].strip()  # after its mark
    except OSError:
        text = ""
    notice = agent_window_notice(cfg, task, datetime.now().astimezone())
    release = releases.get(conn, tid) if task["source"] == db.REPAIR else None
    extra = {}
    if task["source"] == db.UI_SOAK:
        from . import site_checks
        extra["phone"] = site_checks.phone_status(conn) if cfg["jobs"]["night_elves_explore"] else ""
        extra["children"] = [(r["id"], "Repair" if r["source"] == db.UI_REPAIR else r["tier"].title(), r["status"])
                             for r in conn.execute("SELECT * FROM tasks WHERE parent_id=? ORDER BY id", (tid,))]
    return {**extra, "calls": dash.task_calls(conn, tid), "log": dash.task_log(cfg, tid), "plan": text,
            "window_notice": notice if not release else None, "release": release,
            "auto_publish": cfg["jobs"]["panzer_publish"],
            "live": workflow.live_figure(cfg, task, live.stage(task, release))}

def live_json(cfg: dict, conn, tid: int, query: dict) -> dict | None:
    """/t/<id>/live?from=N: the step a task is at and the session log from byte N on (its end
    part when N is -1 or missing). None for a task that doesn't exist."""
    t = db.get(conn, tid)
    if t is None:
        return None
    try:
        offset = int(query.get("from", ["-1"])[0])
    except ValueError:
        offset = -1
    text, nxt, skipped = live.read(cfg, tid, offset)
    where = live.stage(t, releases.get(conn, tid) if t["source"] == db.REPAIR else None)
    if where:
        where["status"] = t["status"]
    return {"id": tid, "status": t["status"], "stage": where, "text": text, "next": nxt,
            "skipped": skipped}

def check_preview(fields, submitted):
    preview = submitted.get("push_preview")
    if preview and preview != fields.get("push_target"):
        raise ValueError("The GitHub destination changed. Check the prompt or enter the destination again.")


def act(cfg: dict, conn, tid: int, d: dict, *, trusted=True) -> str:
    """One change to a task from the web: save, now, override_hours, cancel, retry, archive,
    unarchive, resubmit (put it back with more instructions) or guide (ask a frontier model
    what those instructions should be)."""
    action = d.get("action") or "save"
    if action == "publish":
        if not cfg["push"].get("github_app"):
            raise ValueError("GitHub App publishing is disabled.")
        target = d.get("target")
        publish.destination(cfg, target)
        db.retry_publish(conn, tid, target, str(d.get("oid") or ""))
        if db.get(conn, tid)["publish_state"] == "service_retry":
            return f"#{tid} will retry the Studio service without repeating the push."
        return f"#{tid} will retry the reviewed commit without running the agent again."
    if action in ("resubmit", "guide"):
        t = db.get(conn, tid)
        if t is None:
            raise LookupError(f"no task #{tid}")
        if t["tier"] == "job":
            raise ValueError("Scheduled jobs can only be cancelled or archived.")
        if t["source"] in (db.REPAIR, db.UI_REPAIR):
            raise ValueError("Soak repairs have fixed instructions and a host-controlled publication policy.")
        if action == "guide":
            return guide.start(cfg, conn, t, result_text(cfg, t))
        extra = str(d.get("extra") or "").strip()
        if not extra:
            raise ValueError("write the instructions to add first")
        now = datetime.now()
        prompt = (f"{t['prompt'].rstrip()}\n\nMore instructions, added {now:%b} {now.day} "
                  f"{now:%H:%M}:\n{extra}")
        fields = dict(prompt=prompt, vision=attachments.local_vision(cfg))
        if trusted:
            publish.revise(cfg, t, fields, retry=t["status"] != "queued")
        if t["status"] != "queued":
            db.requeue(conn, tid, **fields)
        else:
            db.change(conn, tid, ("queued",), **fields)
        guide.clear(cfg, tid)
        return (f"#{tid} is in the queue with your instructions added; it runs tonight, or "
                "press Run now")
    if action == "cancel":
        db.cancel(conn, tid)
        return f"Cancelled #{tid}"
    if action == "retry":
        fields = {}
        t = db.get(conn, tid)
        if t and trusted:
            publish.revise(cfg, t, fields, retry=True)
        db.requeue(conn, tid, **fields)
        target = fields.get("push_target")
        return f"#{tid} is back in the queue" + (f" with push to {target}" if target else "")
    if action in ("archive", "unarchive"):
        db.archive(conn, tid, action == "archive")
        return (f"Archived #{tid}; its result is kept and can still be searched and used"
                if action == "archive" else f"#{tid} is back on the recent list")
    if action in ("now", "override_hours"):  # keep old Shortcuts and open browser tabs working
        db.request_override(conn, tid)
        return f"#{tid} is due now. The worker checks within a minute and starts when free."
    if action != "save":
        raise ValueError(f"unknown action {action!r}")
    fields = {k: d[k] for k in ("prompt", "tier", "priority", "criteria", "push_target") if k in d}
    if fields.get("push_target") and cfg["push"].get("github_app"):
        publish.destination(cfg, fields["push_target"])
    if "priority" in fields:
        try:
            fields["priority"] = int(fields["priority"])
        except (TypeError, ValueError):
            raise ValueError("priority must be a number 1-9") from None
    if "at" in d:
        fields["run_after"] = run_after(str(d["at"] or "").strip() or None)
    current = db.get(conn, tid)
    if current is None:
        raise LookupError(f"no task #{tid}")
    if trusted and publish.standing(cfg):
        local = d.get("keep_local") in ("1", True)
        publish.revise(cfg, current, fields, local=local, retry=bool(d.get("queue_push")),
                       automatic=d.get("push_options") == "1" or d.get("keep_local") is False)
    elif d.get("queue_push"):
        publish.intake(cfg, fields.get("prompt", current["prompt"]), fields)
    check_preview(fields, d)
    if d.get("queue_push"):
        if not fields.get("push_target") or not cfg["push"].get("github_app"):
            raise ValueError("Choose one GitHub push target before queueing.")
        if d.get("queue_push") == "now":
            fields.update(run_after=None, override_hours=True)
        db.change(conn, tid, ("failed", "cancelled"), vision=attachments.local_vision(cfg),
                  status="queued", attempts=0, timeouts=0, last_error=None, feedback=None, archived=0,
                  budget_from=db.iso(), **fields)
        return f"Queued #{tid} with one approved push to {fields['push_target']}."
    if not fields:
        raise ValueError("nothing to change")
    db.change(conn, tid, vision=attachments.local_vision(cfg), **fields)
    return f"Saved #{tid}"

def task_json(t) -> dict:
    d = {k: t[k] for k in t.keys() if k not in ("images", "pending_review", "publish_stage")}
    return {**d, "files": attachments.files(t)}

def _trusted_serve(web, peer, local, headers):
    """Only the loopback Serve proxy may identify a configured Tailscale device."""
    if (not web.get("tailscale_login") or not web.get("tailscale_ips")
            or web["host"] != "127.0.0.1" or peer != "127.0.0.1" or local != "127.0.0.1"):
        return False
    host = urlparse(web["public_url"]).netloc
    expected = {"Host": host, "X-Forwarded-Host": host, "X-Forwarded-Proto": "https",
                "Tailscale-User-Login": web["tailscale_login"]}
    if any(headers.get_all(k, []) != [value] for k, value in expected.items()):
        return False
    forwarded = headers.get_all("X-Forwarded-For", [])
    if len(forwarded) != 1 or "Forwarded" in headers or "X-Real-IP" in headers:
        return False
    try:
        addr = ipaddress.ip_address(forwarded[0])
        return any(addr == ipaddress.ip_address(ip) for ip in web["tailscale_ips"])
    except ValueError:
        return False

def _system_proxy(connection):
    """On macOS the Serve network extension runs as a system service. Reject
    connections opened by our own user, including sandboxed agents and checks.
    Only grant access while our end of this exact connection is established."""
    if sys.platform != "darwin":
        return True
    try:
        server, client = connection.getsockname(), connection.getpeername()
        proc = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", "-u", str(os.getuid()), f"-iTCP:{server[1]}",
             "-sTCP:ESTABLISHED", "-Fpn"], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=3, text=True, env={"PATH": "/usr/bin:/usr/sbin:/bin"})
    except (OSError, subprocess.SubprocessError):
        return False
    local, peer = (f"{host}:{port}" for host, port in (server, client))
    lines = proc.stdout.splitlines()
    return (proc.returncode == 0 and f"n{local}->{peer}" in lines and f"n{peer}->{local}" not in lines)

def make_handler(cfg: dict, token: str | None):
    publishing = dict(app=cfg["push"].get("github_app"), site=cfg["web"].get("public_url", ""))
    lan_push = bool(publishing["app"] and cfg["push"].get("lan_prompt_targets"))
    # The browser cookie is derived from the token, so changing the token signs every browser out.
    # The LAN listener reuses the queue routes without any main-site credentials.
    session = (hmac.new(token.encode(), b"night-elves web session", hashlib.sha256).hexdigest()
               if token else None)
    results = Path(cfg["paths"]["results"]).expanduser().resolve()
    max_upload = int(cfg["web"].get("max_upload_mb", 2048)) * 2**20
    # Short-lived state is bound to the signed-in browser. Its separate Lax cookie
    # can accompany GitHub's GET redirect without relaxing the main session cookie.
    registrations = {}
    registration_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _resource_panel(self):
            data = resources.history(cfg, int(time.time()))
            self._send(200, dash.resource_panel(data), HTML)

        def _trusted_phone(self):
            if not token or not _trusted_serve(cfg["web"], self.client_address[0],
                                               self.connection.getsockname()[0], self.headers):
                return False
            if not hasattr(self, "_proxy_ok"):
                self._proxy_ok = _system_proxy(self.connection)
            return self._proxy_ok

        def _trusted_post(self):
            return (self._trusted_phone() and
                    self.headers.get_all("Origin", []) == [cfg["web"]["public_url"].rstrip("/")])

        def _send(self, code, body, ctype="application/json", headers=(), *, manifest=False):
            data = (body if isinstance(body, bytes) else body.encode() if isinstance(body, str)
                    else json.dumps(body).encode())
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if not any(k == "Cache-Control" for k, _ in headers):
                self.send_header("Cache-Control", "no-store")
            if ctype == HTML:
                self.send_header("Content-Security-Policy", CSP.replace("form-action 'self'",
                    "form-action 'self' https://github.com") if manifest else CSP)
                # Browsers send Origin: null for form submissions under no-referrer.
                # Suppress the registration code on the callback page only.
                callback = urlparse(self.path).path in ("/github/created", "/github/installed")
                self.send_header("Referrer-Policy", "no-referrer" if callback else
                                 "strict-origin" if manifest else "same-origin")
                self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, where, cookie=None):
            self._send(303, "", "text/plain", [("Location", where)] + ([("Set-Cookie", cookie)] if cookie else []))

        def _token_ok(self, supplied: str | None) -> bool:
            if not token:
                return False
            bearer = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            return any(s and hmac.compare_digest(s.encode(), token.encode())
                       for s in (bearer, supplied))

        def _cookie_ok(self) -> bool:
            if not session:
                return False
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except Exception:
                return False
            m = jar.get(COOKIE)
            return bool(m) and hmac.compare_digest(m.value.encode(), session.encode())

        def _same_origin(self) -> bool:
            """Browsers send Origin on form posts; refuse ones from another site. SameSite=Strict
            on the cookie already stops this; this is the second lock."""
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            hosts = {self.headers.get("Host"), self.headers.get("X-Forwarded-Host")} - {None}
            return urlparse(origin).netloc in hosts

        def _authed(self, supplied=None) -> bool:
            return (self._token_ok(supplied) or self._trusted_post()
                    or (self._cookie_ok() and self._same_origin()))

        def _cookie(self, value: str, max_age: int) -> str:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            secure = "" if host in ("127.0.0.1", "localhost", "::1") else "; Secure"
            return f"{COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

        def _multipart(self) -> bool:
            return self.headers.get_content_type() == "multipart/form-data"

        def _body(self, staged=None) -> dict:
            """Form fields or a JSON object; with `staged`, a multipart/form-data upload whose
            files are streamed into it."""
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0:
                raise ValueError("negative body length")
            if staged is not None:
                if n > max_upload:
                    raise ValueError(f"the upload is over {max_upload // 2**20} MB")
                return read_multipart(self.rfile, n, self.headers.get_param("boundary") or "",
                                      staged.new_file, self.parts)  # queue() finishes it
            if n > MAX_BODY:
                raise ValueError("body too large")
            raw = self.rfile.read(n).decode(errors="replace")
            self.parts.append(f"{self.headers.get_content_type()} {n}B")
            if self._json():
                d = json.loads(raw or "{}")
                if not isinstance(d, dict):
                    raise ValueError("expected a JSON object")
                return d
            return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

        def _json(self) -> bool:
            return "json" in self.headers.get("Content-Type", "")

        def _wants_json(self) -> bool:
            """Scripts and Shortcuts (JSON bodies, a bearer token, or Accept: JSON) get JSON;
            browsers get redirects back to the pages."""
            return (self._json() or "application/json" in self.headers.get("Accept", "")
                    or self.headers.get("Authorization", "").startswith("Bearer "))

        def _file(self, t, n: int):
            """One attached file. Only images, PDFs and plain text open in the browser;
            everything else (HTML and SVG included) downloads, so an upload can't run as
            part of this site."""
            fs, ps = attachments.files(t), attachments.paths(cfg, t)
            if not 1 <= n <= len(fs) or not ps[n - 1].is_file():
                return self._send(404, {"error": "no such file"})
            f, p = fs[n - 1], ps[n - 1]
            ext = p.suffix.lstrip(".").lower()
            ctype, disp = {"image": (attachments.TYPES.get(ext), "inline"),
                           "pdf": ("application/pdf", "inline"),
                           "text": ("text/plain; charset=utf-8", "inline")}.get(f["kind"], (None, ""))
            if not ctype:
                ctype, disp = "application/octet-stream", "attachment"
            self.send_response(200)
            for k, v in (("Content-Type", ctype), ("Content-Length", str(p.stat().st_size)),
                         ("Content-Disposition", f'{disp}; filename="{p.name}"'),
                         ("Cache-Control", "private, max-age=3600"),
                         ("X-Content-Type-Options", "nosniff")):
                self.send_header(k, v)
            self.end_headers()
            with open(p, "rb") as fh:
                shutil.copyfileobj(fh, self.wfile, CHUNK)

        def _result(self, t) -> str | None:
            return result_text(cfg, t)

        def _download(self, stream, size, name, ctype="application/octet-stream"):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            fallback = re.sub(r"[^a-zA-Z0-9._ -]", "_", name)
            self.send_header("Content-Disposition",
                             f"""attachment; filename="{fallback}"; filename*=UTF-8''{quote(name)}""")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            while size:
                chunk = stream.read(min(size, CHUNK))
                if not chunk:
                    break
                self.wfile.write(chunk)
                size -= len(chunk)

        def _artifact(self, tid, route, query):
            conn = db.connect(cfg["paths"]["db"])
            try:
                t = db.get(conn, tid)
            finally:
                conn.close()
            if t is None:
                return self._send(404, {"error": "no such task"})
            root = Path(cfg["paths"]["work"]).expanduser() / str(tid)
            try:
                if route == "report.md" and t["result_path"]:
                    name = f"{tid}.md"
                    if Path(t["result_path"]).resolve() == results / name:
                        with artifacts.open_file(results, name) as (src, info):
                            return self._download(src, info.st_size, f"task-{tid}.md")
                if t["tier"] != "agent":
                    raise FileNotFoundError
                if not route:
                    return self._send(200, pages.artifact_index(tid, artifacts.catalog(root), query), HTML)
                if route == "workspace.zip":
                    with artifacts.archive(root, artifacts.catalog(root)) as (src, size):
                        return self._download(src, size, f"task-{tid}-workspace.zip", "application/zip")
                if route in ("diff", "changes.patch"):
                    base, head, patch = artifacts.changes(root, tid)
                    if route == "changes.patch":
                        return self._download(io.BytesIO(patch), len(patch), f"task-{tid}.patch")
                    return self._send(200, pages.diff_page(tid, base, head, patch), HTML)
                action, _, name = route.partition("/")
                if action not in ("file", "preview", "image"):
                    raise FileNotFoundError
                name = unquote(name, errors="strict")
                with artifacts.open_file(root, name) as (src, info):
                    f = artifacts.File(name, info.st_size)
                    if action == "file":
                        return self._download(src, f.size, Path(name).name)
                    if action == "image" and f.suffix in artifacts.IMAGES:
                        if f.size > artifacts.MAX_IMAGE:
                            raise artifacts.LimitError("Image too large for a preview.")
                        return self._send(200, src.read(f.size), artifacts.IMAGES[f.suffix],
                                          [("X-Content-Type-Options", "nosniff")])
                    if action == "preview" and f.suffix in artifacts.TEXT:
                        data = src.read(artifacts.MAX_PREVIEW)
                        return self._send(200, pages.preview(tid, f, data), HTML)
            except artifacts.LimitError as exc:
                return self._send(413, pages.export_notice(tid, str(exc)), HTML)
            except (BrokenPipeError, ConnectionResetError):
                return
            except (OSError, UnicodeError, subprocess.SubprocessError):
                pass
            return self._send(404, pages.export_notice(tid, "This artifact is unavailable."), HTML)

        def _live(self, tid, query):
            conn = db.connect(cfg["paths"]["db"])
            try:
                d = live_json(cfg, conn, tid, query)
            finally:
                conn.close()
            return self._send(200, d) if d else self._send(404, {"error": "no such task"})

        def _github(self, u):
            if not token or not cfg["push"].get("github_app"):
                return self._send(404, {"error": "App publishing is disabled"})
            login = github_app.owner(cfg)
            cookie = "__Secure-elves-register"
            try:
                if u.path == "/github/created":
                    query = parse_qs(u.query)
                    state = query.get("state", [""])[0]
                    jar = SimpleCookie()
                    try:
                        jar.load(self.headers.get("Cookie", ""))
                    except Exception:
                        return self._send(403, BAD_TOKEN)
                    with registration_lock:
                        secret, until = registrations.get(state, ("", 0))
                        if (time.monotonic() >= until or cookie not in jar or
                                not hmac.compare_digest(jar[cookie].value.encode(), secret.encode())):
                            return self._send(403, BAD_TOKEN)
                        del registrations[state]
                    slug = github_app.register(cfg, query.get("code", [""])[0])
                    return self._send(200, pages.github_setup(login, slug=slug), HTML,
                                      [("Set-Cookie", f"{cookie}=; Path=/github/created; Secure; Max-Age=0")])
                if u.path == "/github/installed":
                    # Ignore all installation identifiers in the redirect.
                    return self._send(200, pages.github_setup(login), HTML)
                if not (self._trusted_phone() or self._cookie_ok()):
                    return self._send(200, pages.sign_in(github=True), HTML)
                if github_app.path().exists():
                    slug = github_app.load(cfg)["slug"]
                    try:
                        _, info = github_app.installation(cfg)
                    except github_app.AppError as exc:
                        return self._send(200, pages.github_setup(login, slug=slug, error=str(exc)), HTML)
                    return self._send(200, pages.github_setup(login, slug=slug, installed=info), HTML)
                state, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                with registration_lock:
                    now = time.monotonic()
                    for key in [k for k, (_, expiry) in registrations.items() if expiry <= now]:
                        del registrations[key]
                    registrations[state] = (secret, now + 1800)
                data = github_app.manifest(cfg)
                header = f"{cookie}={secret}; Path=/github/created; Max-Age=1800; Secure; HttpOnly; SameSite=Lax"
                return self._send(200, pages.github_setup(login, manifest=data, state=state), HTML,
                                  [("Set-Cookie", header)], manifest=True)
            except github_app.AppError as exc:
                return self._send(400, pages.github_setup(login, error=str(exc)), HTML)

        def do_GET(self, *, lan=False):
            trusted = self._trusted_phone()
            browser = lan or trusted or self._cookie_ok()
            u = urlparse(self.path)
            if lan and u.path == "/github" and publishing["app"] and cfg["web"].get("tailscale_login"):
                return self._redirect(publishing["site"].rstrip("/") + "/github")
            if u.path in ("/github", "/github/created", "/github/installed"):
                return self._github(u)
            msg = parse_qs(u.query).get("m", [None])[0]
            if a := ARTIFACT_PATH.fullmatch(u.path):
                if not browser:
                    return self._redirect("/")
                return self._artifact(int(a.group(1)), a.group(2) or "", parse_qs(u.query))
            if w := WORK_PATH.match(u.path):
                if not browser:
                    return self._redirect("/")
                return self._artifact(int(w.group(1)), "image/" + w.group(2), {})
            if lv := LIVE_PATH.match(u.path):
                if not browser:
                    return self._send(401, {"error": "unauthorized"})
                return self._live(int(lv.group(1)), parse_qs(u.query))
            m = TASK_PATH.match(u.path) or FILE_PATH.match(u.path)
            if u.path in ICON_PATHS:  # no sign-in: iOS fetches it when adding to the Home Screen
                return self._send(200, ICON.read_bytes(), "image/png",
                                  [("Cache-Control", "public, max-age=86400")])
            if u.path == "/":
                if not browser:
                    return self._send(200, pages.login(), HTML)
                conn = db.connect(cfg["paths"]["db"])
                try:
                    qs = parse_qs(u.query)
                    q = " ".join(qs.get("q", [""])[0].split())[:200]
                    found = db.search(conn, q, results) if q else None
                    old = db.list_tasks(conn, limit=300, archived=True) if "archived" in qs else None
                    rows = db.list_tasks(conn, limit=300)
                    use = db.usage(conn, [t["id"] for t in [*rows, *(old or []),
                                                            *(t for t, _ in found or [])]])
                    automatic = publishing["app"] and cfg["push"].get("prompt_targets") and (
                        cfg["push"].get("lan_prompt_targets") if lan else bool(token))
                    return self._send(200, pages.home(rows, msg, use, q, found, old, lan=lan,
                                                       phone_check=cfg["jobs"]["night_elves_explore"],
                                                       automatic=automatic, trusted=trusted, **publishing), HTML)
                finally:
                    conn.close()
            if u.path == "/workflow":  # the flowcharts of how a task is worked
                if not browser:
                    return self._redirect("/")
                page = workflow.preview if parse_qs(u.query).get("preview") == ["1"] else workflow.render
                return self._send(200, page(cfg), HTML)
            if u.path in ("/dashboard", "/dashboard.json"):
                as_json = u.path.endswith(".json")
                if not (lan or trusted or (self._token_ok(None) if as_json else browser)):
                    return self._send(401, {"error": "unauthorized"}) if as_json else self._redirect("/")
                if not as_json and parse_qs(u.query).get("section") == ["bhose"]:
                    return self._resource_panel()
                conn = db.connect(cfg["paths"]["db"])
                try:
                    d = dash.gather(cfg, conn)
                finally:
                    conn.close()
                return (self._send(200, dash.to_json(d)) if as_json
                        else self._send(200, dash.render(d, msg=msg, sign_out=not lan, trusted=trusted), HTML))
            if u.path == "/tasks" or (m and m.group(1) == "tasks"):
                if not (lan or trusted or self._token_ok(None)):
                    return self._send(401, {"error": "unauthorized"})
            elif m:
                if not browser:
                    return self._redirect("/")
            else:
                return self._send(404, {"error": "not found"})
            conn = db.connect(cfg["paths"]["db"])
            try:
                if u.path == "/tasks":
                    if q := parse_qs(u.query).get("q", [""])[0].strip():
                        return self._send(200, [{**task_json(t), "snippet": s}
                                                for t, s in db.search(conn, q, results)])
                    return self._send(200, [task_json(r) for r in db.list_tasks(conn, limit=100)])
                t = db.get(conn, int(m.group(2)))
                if t is None:
                    return self._send(404, {"error": "no such task"})
                if m.re is FILE_PATH:
                    return self._file(t, int(m.group(3)))
                use = db.usage(conn, [t["id"]]).get(t["id"])
                if m.group(1) == "tasks":
                    return self._send(200, {**task_json(t), "result": self._result(t), "usage": use})
                raw = parse_qs(u.query).get("raw", [""])[0] == "1"
                listing = None
                if t["tier"] == "agent":
                    listing = artifacts.catalog(Path(cfg["paths"]["work"]).expanduser() / str(t["id"]))
                shots = ([f.name for f in listing.files if f.suffix in artifacts.IMAGES
                          and f.size <= artifacts.MAX_IMAGE][:24] if listing else [])
                return self._send(200, pages.task(
                    t, self._result(t), msg, raw, shots, use, task_detail(cfg, conn, t),
                    guide.read(cfg, t["id"]), listing=listing, lan=lan and not lan_push,
                    automatic=publish.standing(cfg, lan) and (lan or bool(token)), **publishing), HTML)
            finally:
                conn.close()

        def do_POST(self, *, lan=False):
            u = urlparse(self.path)
            if not (self._multipart() and u.path == "/tasks"):
                return self._post(u, None, lan)
            if not lan and not self._authed():  # before reading what may be a big upload
                self.close_connection = True
                return self._send(401, BAD_TOKEN)
            with attachments.Staged(cfg) as staged:
                return self._post(u, staged, lan)

        def _post(self, u, staged, lan):
            self.parts = []
            try:
                d = self._body(staged)
            except (ValueError, OSError) as e:
                self.close_connection = True  # the rest of the body may still be unread
                if staged is not None and not self._wants_json():
                    return self._redirect("/?m=" + quote(f"Not queued: {e}"))
                return self._send(400, {"error": str(e), "message": f"Not queued: {e}"})
            if u.path == "/soak/phone":
                if (lan or not self._trusted_post() or not cfg["jobs"]["night_elves_explore"]
                        or "iPhone" not in self.headers.get("User-Agent", "")):
                    return self._send(403, BAD_TOKEN)
                from . import site_checks
                if not site_checks.phone_report(cfg, d.get("outcome")):
                    return self._send(400, {"error": "Unknown check"})
                return self._send(200, {"ok": True})
            if u.path == "/login":
                github = d.get("next") == "/github"
                if self._trusted_post():
                    return self._redirect("/github" if github else "/")
                if self._same_origin() and self._token_ok(str(d.get("token", ""))):
                    return self._redirect("/github" if github else "/", self._cookie(session, 365 * 86400))
                time.sleep(1)  # slows guessing; the token is long anyway
                return self._send(401, pages.sign_in("That token didn't match.", github=github), HTML)
            if u.path == "/logout":
                return self._redirect("/", self._cookie("", 0) if self._same_origin() else None)
            local_push = lan and lan_push
            if not local_push and (lan or not token) and (d.get("push_target") or d.get("queue_push") or d.get("action") == "publish"):
                return self._send(403, {"error": "Sign in on the main site to authorize publishing."})
            if u.path == "/github/suggest":
                if not local_push and (lan or not token or not publishing["app"] or not self._authed()):
                    return self._send(403, BAD_TOKEN)
                try:
                    prompt = str(d.get("prompt") or "")
                    if d.get("automatic") is True:
                        if not publish.standing(cfg, lan):
                            return self._send(403, BAD_TOKEN)
                        text = prompt if d.get("editing") is True else parse_inline(prompt)[0]
                        target = publish.prompt_target(cfg, text, preview=True)
                    else:
                        target = publish.suggest(cfg, prompt)
                    return self._send(200, {"target": target})
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
            m = TASK_PATH.match(u.path)
            conn = db.connect(cfg["paths"]["db"])
            try:
                if u.path == "/tasks":
                    if not lan and not self._authed(d.get("token")):
                        return self._send(401, BAD_TOKEN)
                    try:
                        if d.get("push_target") and publishing["app"]:
                            publish.destination(cfg, d["push_target"])
                        text, priority, tier, at, refs = parse_inline(str(d.get("prompt", "")))
                        refs = attachments.parse_refs([*refs, d.get("from") or ""])
                        if d.get("tier") not in (None, "", "auto"):
                            tier = d["tier"]
                        schedule = d.get("schedule")
                        override = schedule == "now" or d.get("override_hours") in (True, "1")
                        if schedule == "at" and not str(d.get("at") or "").strip():
                            raise ValueError("Enter a time or choose Nightly.")
                        # Preserve inline phone shorthand and older clients without a selector.
                        if schedule == "now":
                            after = None
                        else:
                            after = run_after(at if schedule == "nightly" else d.get("at") or at)
                        kw = dict(source="web", tier=tier, run_after=after, override_hours=override,
                                  priority=int(d.get("priority") or priority),
                                  criteria=str(d.get("criteria") or ""), push_target=d.get("push_target"))
                        if parent := self.headers.get("X-Elves-Soak"):
                            from . import site_soak
                            if lan or self.client_address[0] != "127.0.0.1" or not self._cookie_ok():
                                return self._send(403, BAD_TOKEN)
                            kw["parent_id"] = site_soak.authenticate(conn, session, parent, text, tier)
                        if token or lan:
                            publish.intake(cfg, text, kw, lan=lan, local=d.get("keep_local") in ("1", True))
                        check_preview(kw, d)
                        tid, nfiles = queue(cfg, conn, text, staged, refs, **kw)
                    except (ValueError, OSError) as e:
                        if self._wants_json():
                            return self._send(400, {"error": str(e), "message": f"Not queued: {e}"})
                        return self._redirect("/?m=" + quote(f"Not queued: {e}"))
                    msg = queued_msg(tid, after, nfiles, refs)
                    if kw.get("push_target"):
                        msg += f". Approved push to {kw['push_target']}"
                    if kw.get("studio_service"):
                        msg += f". Studio service {kw['studio_service']}"
                    if override:
                        after = db.get(conn, tid)["run_after"]
                        msg += ". Due now. The next attempt can run outside normal hours."
                    named = staged is not None and any(n for _, n in staged.incoming)
                    if not nfiles and (named or any(d.get(k) for k in FILE_FIELDS)):
                        msg += ", but no file came through"  # sent as text, or empty
                    print(f"intake #{tid}: {', '.join(self.parts) or '-'}; "
                          f"fields {sorted(d)}; {nfiles} file(s) kept", flush=True)
                    if not self._wants_json():
                        return self._redirect("/?m=" + quote(msg))
                    return self._send(201, {"id": tid, "status": "queued", "run_after": after,
                                            "files": nfiles, "message": msg,
                                            "push_target": kw.get("push_target") or None,
                                            "studio_service": kw.get("studio_service")})
                if m and m.group(1) == "tasks":
                    if not lan and not self._authed(d.get("token")):
                        return self._send(401, {"error": "unauthorized"})
                    tid = int(m.group(2))
                    try:
                        if lan and not lan_push:
                            # Serialize the permission check with the edit on this connection.
                            conn.execute("BEGIN IMMEDIATE")
                            t = db.get(conn, tid)
                            if t and (t["push_target"] or t["publish_state"] or t["push_mode"] == "standing"):
                                return self._send(403, {"error": "Open this task on the signed-in site."})
                        msg, code = act(cfg, conn, tid, d, trusted=local_push or (not lan and bool(token))), 200
                    except LookupError as e:
                        msg, code = str(e).strip("'\""), 404
                    except ValueError as e:
                        msg, code = str(e), 409 if "can't be changed" in str(e) else 400
                    if not self._wants_json():
                        back = {"home": "/?m=", "archived": "/?archived=1&m="}.get(d.get("back"))
                        return self._redirect((back or f"/t/{tid}?m=") + quote(msg))
                    t = db.get(conn, tid)
                    return self._send(code, {"message": msg, **({"task": task_json(t)} if t else {})})
                if u.path == "/sms":  # Twilio-style webhook: form fields From and Body
                    key = parse_qs(u.query).get("key", [None])[0]
                    if not self._token_ok(key) or d.get("From") not in cfg["web"]["sms_allow"]:
                        return self._send(401, {"error": "unauthorized"})
                    text, priority, tier, at, refs = parse_inline(d.get("Body", ""))
                    after = run_after(at)
                    try:
                        tid, _ = queue(cfg, conn, text, None, refs, source="sms",
                                       priority=priority, tier=tier, run_after=after)
                        msg = html.escape(queued_msg(tid, after, refs=refs))
                    except ValueError as e:
                        msg = html.escape(f"Not queued: {e}")
                    return self._send(200, f"<Response><Message>{msg}</Message></Response>",
                                      "text/xml")
                self._send(404, {"error": "not found"})
            except ValueError as e:
                self._send(400, {"error": str(e)})
            finally:
                conn.close()

        def log_message(self, fmt, *args):
            line = (fmt % args).split("?")[0]  # never log the key in a query string
            print(f"{self.address_string()} {line}", flush=True)
    return Handler

def _view_subnet(value):
    """An invalid setting leaves the dashboard behind its usual sign-in."""
    if not value:
        return None
    if isinstance(value, str) and "/" in value:
        try:
            net = ipaddress.IPv4Network(value)
        except ValueError:
            pass
        else:
            if any(net.subnet_of(ipaddress.IPv4Network(block)) for block in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
                return net
    print("Invalid web.view_lan_subnet. Keeping dashboard sign-in for all clients.", flush=True)
    return None


def _direct_lan(subnet, peer, local, headers, hostname):
    """Check both ends of the actual socket. Never trust a proxy's claimed source."""
    if subnet is None or any(h.lower().startswith("x-forwarded-") or
                             h.lower() in ("forwarded", "x-real-ip") for h in headers):
        return False
    address, port = local[:2]
    if ipaddress.ip_address(peer) not in subnet or ipaddress.ip_address(address) not in subnet:
        return False
    # Limit cookie-free access to the Studio's own names and address.
    hosts = headers.get_all("Host", [])
    if len(hosts) != 1:
        return False
    host = hosts[0].lower()
    names = {address, hostname.lower(), hostname.split(".")[0].lower() + ".local"}
    return any(host == f"{name}:{port}" or (port == 80 and host == name) for name in names)


def make_view_handler(cfg: dict, token: str):
    """The view token only grants read access. Queue access requires a direct LAN connection
    on every request and an explicit opt-in. Never issue a control cookie on this listener."""
    session = hmac.new(token.encode(), b"night-elves view session", hashlib.sha256).hexdigest()
    name = COOKIE + "_view"
    tasks = bool(cfg["web"].get("view_tasks", True))
    subnet = _view_subnet(cfg["web"].get("view_lan_subnet"))
    hostname = socket.gethostname()

    controls = subnet is not None and cfg["web"].get("view_lan_control") is True

    class View(make_handler(cfg, None)):
        def _direct(self):
            return _direct_lan(subnet, self.client_address[0], self.connection.getsockname(),
                               self.headers, hostname)

        def _signed_in(self) -> bool:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except Exception:
                return False
            m = jar.get(name)
            return bool(m) and hmac.compare_digest(m.value.encode(), session.encode())

        def _view_cookie(self, value: str, max_age: int) -> tuple[str, str]:
            return ("Set-Cookie", f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict")

        def do_GET(self):
            direct = self._direct()
            if controls and direct:
                return super().do_GET(lan=True)
            path = urlparse(self.path).path
            if path in ICON_PATHS:
                return self._send(200, ICON.read_bytes(), "image/png")
            m = re.fullmatch(r"/t/(\d+)", path) if tasks else None
            lv = LIVE_PATH.fullmatch(path) if tasks else None
            if path not in ("/", "/dashboard", "/workflow") and not m and not lv:
                return self._send(404, "not found", "text/plain")
            if not direct and not self._signed_in():
                return self._send(200, dash.login(), HTML)
            if path == "/dashboard" and parse_qs(urlparse(self.path).query).get("section") == ["bhose"]:
                return self._resource_panel()
            if path == "/workflow":
                page = workflow.preview if parse_qs(urlparse(self.path).query).get("preview") == ["1"] else workflow.render
                return self._send(200, page(cfg, links=False), HTML)
            if lv:  # a running task's step and session log, to read
                return self._live(int(lv.group(1)), parse_qs(urlparse(self.path).query))
            conn = db.connect(cfg["paths"]["db"])
            try:
                if m:  # one task, to read: nothing here can change or queue anything
                    t = db.get(conn, int(m.group(1)))
                    if t is None:
                        return self._send(404, "no such task", "text/plain")
                    return self._send(200, pages.task(
                        t, result_text(cfg, t), usage=db.usage(conn, [t["id"]]).get(t["id"]),
                        detail=task_detail(cfg, conn, t), readonly=True,
                        elsewhere=cfg["web"].get("public_url", "")), HTML)
                d = dash.gather(cfg, conn)
            finally:
                conn.close()
            self._send(200, dash.render(d, links=False, tasks=tasks, sign_out=not direct), HTML)

        def do_POST(self):
            path = urlparse(self.path).path
            if controls and self._direct() and (re.fullmatch(r"/tasks(?:/\d+)?", path)
                    or (path == "/github/suggest" and cfg["push"].get("lan_prompt_targets"))):
                # A browser on the LAN can visit an unrelated website. Reject foreign
                # and missing origins before reading a form or staging an upload.
                expected = "http://" + self.headers["Host"].lower()
                if self.headers.get_all("Origin", []) != [expected]:
                    self.close_connection = True
                    return self._send(403, {"error": "expected a same-origin LAN request"})
                return super().do_POST(lan=True)
            if path not in ("/login", "/logout"):
                self.close_connection = True
                return self._send(404, "not found", "text/plain")
            origin = self.headers.get("Origin")
            same = origin is None or urlparse(origin).netloc == self.headers.get("Host")
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 <= n <= 4096:
                    raise ValueError
            except ValueError:
                self.close_connection = True
                return self._send(400, "invalid form length", "text/plain")
            d = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode(errors="replace")).items()}
            if path == "/logout" and same:
                return self._send(303, "", "text/plain", [("Location", "/"), self._view_cookie("", 0)])
            if path != "/login":
                return self._send(404, "not found", "text/plain")
            supplied = d.get("token", "")
            if same and hmac.compare_digest(supplied.encode(), token.encode()):
                return self._send(303, "", "text/plain",
                                  [("Location", "/"), self._view_cookie(session, 365 * 86400)])
            time.sleep(1)
            self._send(401, dash.login("That token didn't match."), HTML)

        def log_message(self, fmt, *args):
            print(f"view {self.address_string()} {(fmt % args).split('?')[0]}", flush=True)
    return View

def serve(cfg: dict) -> None:
    token = os.environ.get(cfg["web"]["token_env"], "")
    if len(token) < 16:
        raise SystemExit(f"Set {cfg['web']['token_env']} to a secret of at least 16 characters.")
    if port := int(cfg["web"].get("view_port") or 0):
        view = os.environ.get(cfg["web"]["view_token_env"], "")
        if len(view) < 12 or view == token:
            print(f"dashboard for the local network is off: set {cfg['web']['view_token_env']} to a "
                  "secret of at least 12 characters, different from the main token", flush=True)
        else:
            lan = ThreadingHTTPServer((cfg["web"]["view_host"], port), make_view_handler(cfg, view))
            threading.Thread(target=lan.serve_forever, daemon=True).start()
            print(f"night-elves LAN dashboard on http://{cfg['web']['view_host']}:{port}",
                  flush=True)
    addr = (cfg["web"]["host"], cfg["web"]["port"])
    print(f"night-elves intake on http://{addr[0]}:{addr[1]}")
    with ThreadingHTTPServer(addr, make_handler(cfg, token)) as server:
        if cfg["jobs"].get("night_elves_soak"):
            from . import site_soak
            session = hmac.new(token.encode(), b"night-elves web session", hashlib.sha256).hexdigest()
            threading.Thread(target=site_soak.monitor, args=(cfg, COOKIE, session),
                             name="night-elves-soak", daemon=True).start()
        if cfg.get("services", {}).get("bhose"):
            threading.Thread(target=resources.monitor, args=(cfg,), name="bhose-metrics", daemon=True).start()
        server.serve_forever()
