"""Model backends. Each one takes a prompt and returns a Result."""
from __future__ import annotations
import base64, json, os, signal, subprocess, time, urllib.request
from dataclasses import dataclass
from . import auth, diagnostics, verify

class BackendError(RuntimeError):
    pass

class CeilingError(BackendError):
    """The task has used its share of API credit (budget.max_usd_per_task); trying again
    wouldn't help."""

class SpentError(BackendError):
    """A call that failed after it was billed; result holds the tokens and cost to record."""
    def __init__(self, msg, result):
        super().__init__(msg)
        self.result = result

class LoginRequired(SpentError):
    """The CLI cannot start work until its owner signs in again."""

class NetworkBlocked(SpentError):
    """A required source is inaccessible. Repeating the same attempt cannot fix policy."""

class Incomplete(SpentError):
    """The worker explicitly reported incomplete work even though the CLI also failed."""

class TimedOut(SpentError):
    """A command that was stopped at its time limit. It was working, not broken: result holds
    what it had printed by then."""

@dataclass
class Result:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    usd: float = 0.0          # billed against the API credit (anthropic_api only)
    est_usd: float | None = None  # what the work would cost at API prices; None = usd
    error: str = ""           # a failure the tool reported in its output, whatever its exit code

SERVER_TOOLS = {"web_search": "web_search_20260209", "web_fetch": "web_fetch_20260209"}
SEARCH_USD = 0.01  # per web search request
MAX_CONTINUES = 8  # pause_turn continuations of one request (long server-tool loops)
WRAP_UP = ("Stop here: this task has reached its spending limit, so there is no more searching "
           "or reading. Write the finished result now from what you have gathered. Say plainly "
           "what you could not check or finish.")

def _post(url: str, headers: dict, body: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:  # network, HTTP status, bad JSON
        detail = ""
        if hasattr(e, "read"):
            detail = e.read().decode(errors="replace")[:500]
        raise BackendError(f"{url}: {e} {detail}".strip()) from e

class OpenAICompat:
    """Any OpenAI-compatible server: Ollama, LM Studio, mlx_lm.server, llama.cpp."""
    def __init__(self, name, c):
        self.name, self.c = name, c
    def run(self, prompt, system=None, files=()) -> Result:
        """files: images, sent as data URLs, if the backend has vision = true. The backend's
        `extra` table is added to the request as it is (reasoning_effort, temperature...)."""
        content = prompt
        if files:
            if not self.c.get("vision"):
                raise BackendError(f"{self.name}: this backend can't read images")
            from .attachments import TYPES
            content = [{"type": "text", "text": prompt}]
            for p in files:
                media = TYPES.get(p.suffix.lstrip(".").lower())
                try:
                    if not media:
                        raise KeyError(p.suffix)
                    data = base64.b64encode(p.read_bytes()).decode()
                except (OSError, KeyError) as e:
                    raise BackendError(f"{self.name}: can't attach {p.name}: {e}") from e
                content.append({"type": "image_url",
                                "image_url": {"url": f"data:{media};base64,{data}"}})
        msgs = ([{"role": "system", "content": system}] if system else []) + \
               [{"role": "user", "content": content}]
        key = os.environ.get(self.c.get("api_key_env", ""), "none")
        d = _post(self.c["base_url"].rstrip("/") + "/chat/completions",
                  {"Authorization": f"Bearer {key}"},
                  {"model": self.c["model"], "messages": msgs,
                   "max_tokens": self.c.get("max_tokens", 4096), **self.c.get("extra", {})},
                  self.c.get("timeout", 1800))
        try:
            text = (d["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise BackendError(f"{self.name}: unexpected response {str(d)[:300]}") from e
        u = d.get("usage") or {}
        if d["choices"][0].get("finish_reason") == "length":
            raise SpentError(f"{self.name}: reply truncated at the token limit",
                             Result(text, u.get("prompt_tokens", 0), u.get("completion_tokens", 0)))
        return Result(text, u.get("prompt_tokens", 0), u.get("completion_tokens", 0), 0.0)

class AnthropicAPI:
    """Claude API with a Console key; this is what spends the monthly API credit."""
    def __init__(self, name, c):
        self.name, self.c = name, c
    def run(self, prompt, system=None, files=(), budget_usd=None) -> Result:
        """files: images and PDFs (by suffix), sent ahead of the prompt. budget_usd: what this
        call may still cost. Anthropic's tool loop hands the turn back every ten steps
        (pause_turn); once the cost so far has reached the budget it isn't sent back to carry
        on, but once more without tools, to write the answer from what was gathered. So the
        budget can be passed by up to ten steps plus that last call."""
        key = os.environ.get(self.c.get("api_key_env", "ANTHROPIC_API_KEY"))
        if not key:
            raise BackendError(f"{self.name}: API key env var is not set")
        content = prompt
        if files:
            from .attachments import TYPES
            content = []
            for p in files:
                ext = p.suffix.lstrip(".").lower()
                kind, media = (("document", "application/pdf") if ext == "pdf"
                               else ("image", TYPES.get(ext)))
                try:
                    if not media:
                        raise KeyError(ext)
                    data = base64.b64encode(p.read_bytes()).decode()
                except (OSError, KeyError) as e:
                    raise BackendError(f"{self.name}: can't attach {p.name}: {e}") from e
                content.append({"type": kind, "source": {"type": "base64", "media_type": media,
                                                         "data": data}})
            content.append({"type": "text", "text": prompt})
        messages = [{"role": "user", "content": content}]
        # Thinking is always on for current Opus models and counts against max_tokens, so
        # leave plenty: 8k was used up by thinking before any answer on hard tasks.
        body = {"model": self.c["model"], "max_tokens": self.c.get("max_tokens", 32000),
                "messages": messages}
        if self.c.get("effort"):
            body["output_config"] = {"effort": self.c["effort"]}
        if system:
            body["system"] = system
        tools = [{"type": SERVER_TOOLS[t], "name": t, "max_uses": self.c.get("max_tool_uses", 20)}
                 for t in self.c.get("server_tools", []) if t in SERVER_TOOLS]
        if tools:
            body["tools"] = tools
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        if self.c.get("fallbacks", True):  # a declined request is re-run on another model
            headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
            body["fallbacks"] = "default"
        tin = tout = searches = 0
        def cost():
            return ((tin * self.c.get("price_in", 0.0) + tout * self.c.get("price_out", 0.0)) / 1e6
                    + searches * SEARCH_USD)
        capped = False
        for _ in range(MAX_CONTINUES + 1):
            try:
                d = _post("https://api.anthropic.com/v1/messages", headers, body,
                          self.c.get("timeout", 1800))
            except BackendError as e:
                if tin or tout:  # an earlier part of this turn was billed
                    raise SpentError(str(e), Result("", tin, tout, cost())) from e
                raise
            u = d.get("usage") or {}
            tin += (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                    + u.get("cache_creation_input_tokens", 0))
            tout += u.get("output_tokens", 0)
            searches += (u.get("server_tool_use") or {}).get("web_search_requests", 0)
            if d.get("stop_reason") != "pause_turn" or capped:
                break
            # A long server-tool turn, handed back part-way: send it back to carry on, or, at
            # the spending limit, to finish without its tools.
            messages.append({"role": "assistant", "content": d.get("content", [])})
            if budget_usd is not None and cost() >= budget_usd:
                capped = True
                messages.append({"role": "user", "content": WRAP_UP})
                body.pop("tools", None)
        usd = cost()
        blocks = d.get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        if capped and text.strip():
            text = (text.rstrip() + f"\n\n---\n*night-elves: stopped at this task's spending "
                    f"limit (${usd:.2f} used in this call), so the answer above was written "
                    "from what had been gathered by then.*")
        if not text.strip():
            stop = d.get("stop_reason")
            if stop == "max_tokens":
                why = (f"used all {body['max_tokens']} output tokens (thinking counts) before "
                       "answering; raise max_tokens")
            elif stop == "refusal":
                det = d.get("stop_details") or {}
                why = f"declined ({det.get('category') or 'no category'}): {det.get('explanation') or ''}"
            else:
                why = f"no text in the reply (stop_reason {stop})"
            raise SpentError(f"{self.name}: {why}", Result("", tin, tout, usd))
        return Result(text, tin, tout, usd)

LIVE_POLL = 2  # seconds between looks at a command's output while something follows it

def _workspace(cwd):
    """Ignore agent session logs, caches and build churn when looking for progress."""
    files = {}
    for root, dirs, names in os.walk(cwd):
        dirs[:] = [d for d in dirs if d not in {
            ".git", ".cache", ".venv", ".claude", ".opencode", ".build", "__pycache__",
            "venv", "node_modules", "target"} and not d.endswith(".gitdir")]
        for name in names:
            path = os.path.join(root, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue  # temporary file already gone
            files[path] = (st.st_mtime_ns, st.st_size)
    return files

def _commands(data):
    """Count a completed shell command once. Repeating the same tool loop isn't progress."""
    for line in (data or b"").splitlines():
        try:
            part = json.loads(line)["part"]
            state = part["state"]
            if part["tool"] in ("bash", "shell") and state["status"] == "completed":
                cmd = state["input"]["command"]
                if isinstance(cmd, str) and cmd.strip():
                    yield cmd.strip()
        except (ValueError, KeyError, TypeError):
            continue

class Command:
    """A CLI that takes a prompt and prints an answer: `claude -p`, `codex exec`, `hermes`.
    Put "{prompt}" in argv to pass the prompt as an argument; otherwise it goes on stdin.
    Runs without a shell. Flat-rate tools record $0 and are limited by runs per night.
    Variables in env_unset are removed first: with ANTHROPIC_API_KEY set, `claude -p` bills the
    API instead of the subscription, and the ledger would record that spend as $0. ELVES_TOKEN
    goes too, so a tool-using agent can't queue tasks for itself. `env` adds variables.
    It runs in its own process group, so a timeout also kills anything it started."""
    def __init__(self, name, c):
        self.name, self.c = name, c
    def run(self, prompt, system=None, cwd=None, args=(), deadline=None, live=None, research_url=None) -> Result:
        """args: extra arguments put after argv, such as a session id. live: called with
        each new piece of stdout (and stderr) as it arrives, every LIVE_POLL seconds, so a
        task's page can follow the run (see live.Stream)."""
        full = f"{system}\n\n{prompt}" if system else prompt
        argv = [os.path.expanduser(a) if a.startswith("~/") else a for a in self.c["argv"]]
        as_arg = any("{prompt}" in a for a in argv)
        argv = [a.replace("{prompt}", full) for a in argv] + list(args)
        try:
            env = auth.claude_env(self.c, environ(self.c, cwd))
        except (OSError, ValueError) as e:
            raise LoginRequired(f"{self.name}: check the worker's Claude token with elf auth.",
                                Result("")) from e
        if research_url:
            env["ELVES_WEB"] = research_url
        if cwd:
            env["PWD"] = os.path.realpath(cwd)  # OpenCode uses PWD to locate its project
        limit = self.c.get("timeout", 1800)
        stall = self.c.get("stall_timeout", 0) if cwd else 0
        snapshot = _workspace(cwd) if stall else None
        seen, consumed = set(), 0
        started = last = looked = time.monotonic()
        if deadline is not None:
            limit = min(limit, deadline - started)
            if limit <= 0:
                raise TimedOut(f"{self.name}: nightly deadline reached", Result(""))
        try:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL if as_arg else subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 env=env, cwd=cwd, start_new_session=True)
        except OSError as e:
            raise BackendError(f"{self.name}: {e}") from e
        reason = f"timed out after {limit:g} s"
        pending = None if as_arg else full
        watch = getattr(live, "network", None)
        shown = {"out": 0, "err": 0}  # bytes of each already passed to live
        def feed(out, err):
            if live is None:
                return
            for key, data in (("out", out), ("err", err)):
                if isinstance(data, str):
                    data = data.encode()
                data = data or b""
                if len(data) > shown[key]:
                    try:
                        live(data[shown[key]:].decode(errors="replace"))
                    except Exception:  # watching the run must never break it
                        pass
                    shown[key] = len(data)
        try:
            while True:
                now = time.monotonic()
                wait = started + limit - now
                if stall:
                    wait = min(wait, 30, stall / 4, last + stall - now)
                if live is not None:
                    wait = min(wait, LIVE_POLL)
                try:
                    out, err = p.communicate(pending, timeout=max(0.001, wait))
                    feed(out, err)
                    break
                except subprocess.TimeoutExpired as partial:
                    pending = None  # communicate retains unconsumed input across polls
                    now = time.monotonic()
                    feed(partial.stdout, partial.stderr)
                    if watch and watch.stop:
                        raise
                    if now >= started + limit or (not stall and live is None):
                        raise
                    if not stall:
                        continue
                    if now - looked < min(30, stall / 4) and now - last < stall:
                        continue  # polled early for live output; the workspace can wait
                    looked = now
                    current = _workspace(cwd)
                    # communicate returns all stdout so far. Parse only complete new events.
                    data = partial.stdout or b""
                    end = data.rfind(b"\n", consumed) + 1
                    commands = set()
                    if end > consumed:
                        commands = set(_commands(data[consumed:end]))
                        consumed = end
                    if current != snapshot or commands - seen:
                        last = now
                        snapshot = current
                        seen.update(commands)
                    if now - last >= stall:
                        reason = f"stalled for {stall:g} s without file changes or new commands"
                        raise
        except subprocess.TimeoutExpired as e:
            out = e.stdout or ""
            for sig in (signal.SIGTERM, signal.SIGKILL):  # TERM first lets claude stop its tools
                try:
                    os.killpg(p.pid, sig)
                    out = p.communicate(timeout=10)[0] or out
                    break
                except ProcessLookupError:
                    break
                except subprocess.TimeoutExpired:
                    continue
            if isinstance(out, bytes):
                out = out.decode(errors="replace")
            res = parse_output(self.c.get("output", "text"), out)
            if watch and watch.stop:
                raise NetworkBlocked(watch.reason(), res) from e
            raise TimedOut(f"{self.name}: {reason}", res) from e
        try:  # a server an agent forgot to stop would hold its port when the check runs
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        kind = self.c.get("output", "text")
        res = parse_output(kind, out)
        if watch and watch.stop:
            raise NetworkBlocked(watch.reason(), res)
        if p.returncode or res.error:
            # Claude prints unrelated sandbox notices on stderr even when its JSON result
            # on stdout explains the failure. Prefer the structured diagnostic.
            detail = res.error or (res.text if kind == "claude-json" else "") or err.strip() or res.text
            if not out.strip() and err.strip():
                detail = err.strip()
            if (kind == "claude-json" or os.path.basename(argv[0]) == "claude") and not (
                    res.tokens_in or res.tokens_out) and any(
                        s in (detail + "\n" + res.text + "\n" + err).lower() for s in
                        ("failed to authenticate", "authentication_failed", "claude auth login",
                         "login reached its time limit", "not logged in", "login expired",
                         "invalid oauth token", "oauth token has expired")):
                if "CLAUDE_CODE_OAUTH_TOKEN" in env:
                    raise LoginRequired(f"{self.name}: renew the Claude automation token with "
                                        "claude setup-token and elf auth --install-claude.", Result(""))
                raise LoginRequired(f"{self.name}: Claude login required. Run `claude auth login` "
                                    "on the worker Mac or install a setup token.", Result(""))
            if cwd and kind == "opencode-json" and verify.contract(res.text)[0] == "INCOMPLETE":
                if blocked := diagnostics.blocked_reason(res.text):
                    raise NetworkBlocked(blocked, res)
                raise Incomplete(diagnostics.incomplete(res.text), res)
            prefix = f"exit {p.returncode}: " if p.returncode else ""
            raise SpentError(f"{self.name}: {prefix}{(detail or out.strip())[-500:]}", res)
        return res

def parse_output(kind: str, out: str) -> Result:
    """A command's stdout as a Result. "claude-json" is `claude -p --output-format json`;
    "opencode-json" is `opencode run --format json`, "codex-json" is `codex exec --json` and
    "cmd-json" is Command Code's `cmd -p --output-format json` (all one event per line), and
    "agy-json" is Antigravity's `agy -p --output-format json` (one object when the run ends).
    Their token counts and API-price estimates are recorded; a flat-rate tool bills nothing
    (usd 0)."""
    if kind == "agy-json":
        d = None
        for line in reversed(out.strip().splitlines()):  # sign-in prompts come before it
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and "status" in d:
                break
            d = None
        if d is None:
            return Result(out.strip())
        u = d.get("usage") or {}
        text = str(d.get("response") or "").strip()
        error = ""
        if d.get("status") != "SUCCESS" or d.get("error"):
            error = f"{d.get('status')}: {d.get('error') or 'the run did not finish'}"
        return Result(text, u.get("input_tokens", 0) + u.get("cache_read_tokens", 0),
                      u.get("output_tokens", 0) + u.get("thinking_tokens", 0), error=error)
    if kind == "claude-json":
        for line in reversed(out.splitlines()):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and ("result" in d or "is_error" in d or
                                        d.get("type") == "result" or d.get("error")):
                break
        else:
            return Result("", error=out.strip() or "Missing Claude JSON result")
        u = d.get("usage") or {}
        tin = (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
               + u.get("cache_creation_input_tokens", 0))
        text = str(d.get("result") or "").strip()
        error = ""
        if d.get("is_error") or d.get("error") or str(d.get("subtype", "")).startswith("error"):
            error = str(d.get("error") or d.get("errors") or text or d.get("subtype") or
                        "Claude reported an error")
        return Result(text, tin, u.get("output_tokens", 0), 0.0,
                      float(d.get("total_cost_usd") or 0.0), error)
    if kind == "opencode-json":
        texts, tin, tout, cost, other, error = [], 0, 0, 0.0, [], ""
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                if line.strip():
                    other.append(line)
                continue
            if not isinstance(ev, dict):
                continue
            part = ev.get("part") or {}
            if ev.get("type") == "text" and part.get("text"):
                texts.append(part["text"].strip())
            elif ev.get("type") == "step_finish":
                t = part.get("tokens") or {}
                c = t.get("cache") or {}
                tin += t.get("input", 0) + c.get("read", 0) + c.get("write", 0)
                tout += t.get("output", 0) + t.get("reasoning", 0)
                cost += float(part.get("cost") or 0.0)
            elif ev.get("type") == "error":
                error = f"Error: {json.dumps(ev.get('error') or ev)[:500]}"
                texts.append(error)
        return Result("\n\n".join(texts + other).strip(), tin, tout, 0.0, cost, error)
    if kind == "cmd-json":
        final, said, errors, tin, tout, other = "", [], [], 0, 0, []
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                if line.strip():
                    other.append(line)
                continue
            if not isinstance(ev, dict):
                continue
            inner = ev.get("event") or {}
            if ev.get("type") == "result":  # the last line: the answer and the run's totals
                u = ev.get("usage") or {}
                tin, tout = u.get("inputTokens", 0), u.get("outputTokens", 0)  # cached ones included
                final = str(ev.get("finalText") or "").strip()
                if ev.get("error"):
                    errors.append(str(ev["error"])[:500])
            elif inner.get("type") == "text_delta":
                said.append(str(inner.get("delta") or ""))
            elif inner.get("type") == "message_end":
                said.append("\n\n")
            elif inner.get("type") == "run_error":
                errors.append(f"Error: {str((inner.get('error') or {}).get('message') or inner)[:500]}")
        # A run stopped at its time limit has no result line: what it had said by then stands in.
        final = final or "".join(said).strip()
        return Result("\n\n".join([final, *dict.fromkeys(errors), *other]).strip(), tin, tout,
                      error="\n".join(dict.fromkeys(errors)))
    if kind == "codex-json":
        said, errors, tin, tout, other = "", [], 0, 0, []
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                if line.strip():
                    other.append(line)
                continue
            if not isinstance(ev, dict):
                continue
            item = ev.get("item") or {}
            if ev.get("type") == "item.completed" and item.get("type") == "agent_message":
                said = str(item.get("text") or "").strip() or said  # the last message is the answer
            elif ev.get("type") == "turn.completed":
                errors.clear()  # recoverable transport errors can precede a completed turn
                u = ev.get("usage") or {}
                tin += u.get("input_tokens", 0)
                tout += u.get("output_tokens", 0)
            elif ev.get("type") in ("error", "turn.failed"):
                msg = ev.get("message") or (ev.get("error") or {}).get("message") or json.dumps(ev)
                errors.append(f"Error: {str(msg)[:500]}")
        return Result("\n\n".join([said, *errors, *other]).strip(), tin, tout,
                      error="\n".join(errors))
    return Result(out.strip())

def environ(c: dict, cwd: str | None) -> dict:
    """The environment a command backend (and an agent's check) runs with: env_unset removed,
    then the backend's env table added, with "{cwd}" replaced by the task's workspace."""
    drop = set(c.get("env_unset", ["ANTHROPIC_API_KEY", "ELVES_TOKEN", "ELVES_READER_TOKEN",
                                    "ELVES_VIEW_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
                                    "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                                    "SSH_AUTH_SOCK", "GIT_ASKPASS"]))
    env = {k: v for k, v in os.environ.items() if k not in drop}
    for k, v in c.get("env", {}).items():
        if "{cwd}" not in v or cwd:
            env[k] = os.path.expanduser(v.replace("{cwd}", cwd or ""))
    # Even env_unset=[] must not pass the worker's OAuth secrets to a check or local model.
    for name in ("ELVES_WEB", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(name, None)
    return env

TYPES = {"openai_compat": OpenAICompat, "anthropic_api": AnthropicAPI, "command": Command}

def build(cfg: dict) -> dict:
    out = {}
    for name, c in cfg["backends"].items():
        if not c.get("enabled", True):
            continue
        if c.get("type") not in TYPES:
            raise ValueError(f"backend {name}: unknown type {c.get('type')!r}")
        out[name] = TYPES[c["type"]](name, c)
    return out
