"""Unattended worker credentials. No task inputs, tokens in argv, or raw CLI output."""
from __future__ import annotations
import getpass, json, os, re, stat, subprocess, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

def token_path() -> Path:
    # Already denied by the Studio's agent and verification sandboxes.
    return Path.home() / ".config/night-elves/claude.oauth"

def read_token() -> str | None:
    path = token_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("Claude automation token must be a private, owner-only file")
        return validate(f.read(4097).decode("ascii").strip())

def validate(token: str) -> str:
    if not re.fullmatch(r"sk-ant-oat[A-Za-z0-9_.~-]{20,4086}", token):
        raise ValueError("Expected the OAuth token from claude setup-token")
    return token

def claude_env(c: dict, env: dict) -> dict:
    """Only the Claude CLI itself gets this environment. Never use it for CHECK."""
    if not c.get("use_setup_token"):
        return env
    if os.path.basename(c["argv"][0]) != "claude":
        raise ValueError("use_setup_token requires the Claude executable")
    env = dict(env, CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1")
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        env.pop(name, None)
    if token := read_token():
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    return env

def install(token: str) -> None:
    """Atomically replace only this worker's token. The directory is outside the repo."""
    path = token_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as f:
        try:
            f.write(validate(token) + "\n")
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)

def _run(args, env, timeout=15):
    return subprocess.run(args, env=env, cwd=Path.home(), timeout=timeout, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, check=False)

def _worker(cfg):
    return next((c for c in cfg["backends"].values() if c.get("enabled", True)
                 and c.get("use_setup_token") and c.get("type") == "command"
                 and os.path.basename(c["argv"][0]) == "claude"), None)

def setup(cfg) -> int:
    from .backends import environ
    c = _worker(cfg)
    if not c:
        print("Enable use_setup_token for the Claude backend first.", file=sys.stderr)
        return 2
    try:
        if sys.stdin.isatty():
            token = getpass.getpass("Paste the token from claude setup-token (input hidden): ")
        else:
            token = sys.stdin.readline(4097)
        token = validate(token.strip())
        # Verify with a tiny subscription request before replacing the working credential.
        env = environ(c, None)
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
            env.pop(name, None)
        env.update(CLAUDE_CODE_OAUTH_TOKEN=token, CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1")
        result = _run([os.path.expanduser(c["argv"][0]), "-p", "--restricted", "--strict-mcp-config",
                       "--tools", "", "--max-turns", "1", "--no-session-persistence",
                       "--output-format", "json", "Reply with only OK."], env, 60)
        data = json.loads(result.stdout)
        if (result.returncode or not isinstance(data, dict) or data.get("is_error")
                or not data.get("usage", {}).get("output_tokens")):
            raise ValueError("Claude authentication failed")
        install(token)
    except (EOFError, OSError, ValueError, subprocess.SubprocessError):
        print("Could not verify and store the Claude setup token. Previous settings preserved.",
              file=sys.stderr)
        return 1
    print("Verified and installed the Claude automation token. The next worker will use it.")
    return 0

def checks(cfg, now=None):
    """Yield (problem, summary). No model requests, and never echo provider diagnostics."""
    from .backends import environ
    now = now or datetime.now(timezone.utc)
    c = _worker(cfg)
    if c:
        try:
            env = claude_env(c, environ(c, None))
            if "CLAUDE_CODE_OAUTH_TOKEN" in env:
                # setup-token lasts a year from generation, which can predate installation.
                installed = datetime.fromtimestamp(token_path().stat().st_mtime, timezone.utc)
                due = installed + timedelta(days=335)
                yield now >= due, (f"Claude automation token installed {installed.date()}. "
                                   f"Renew by {due.date()} or earlier for an older token.")
            else:
                p = _run([os.path.expanduser(c["argv"][0]), "auth", "status", "--json"], env)
                d = json.loads(p.stdout)
                if p.returncode or not isinstance(d, dict) or not d.get("loggedIn"):
                    yield True, "Claude login unavailable in this session. Use elf auth --install-claude."
                elif d.get("loginExpiresAt"):
                    # Claude may stop up to three days before the upper bound it reports.
                    end = datetime.fromisoformat(str(d["loginExpiresAt"]))
                    due = end - timedelta(days=10)
                    yield now >= due, (f"Claude interactive login. Renew by {due.date()} "
                                       "or install a one-year token with elf auth --install-claude.")
                else:
                    yield False, "Claude reports a login. Expiration unknown."
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            yield True, "Claude credentials could not be checked. Run elf auth on the worker."
    owner = cfg["github"]["owner"]
    if cfg["push"].get("github_app"):
        from . import github_app
        try:
            github_app.installation(cfg)
            yield False, f"GitHub App installation verified for {owner}."
        except github_app.AppError as exc:
            yield True, f"GitHub App for {owner}. {exc} See {cfg['web']['public_url'].rstrip('/')}/github."
    elif owner and cfg["github"].get("check_host_login"):
        try:
            p = _run(["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"],
                     dict(os.environ, GH_PROMPT_DISABLED="1"))
            ok = p.returncode == 0 and p.stdout.strip().lower() == owner.lower()
        except (OSError, subprocess.SubprocessError):
            ok = False
        yield not ok, (f"GitHub host login verified for {owner}." if ok else
                       f"Cannot verify GitHub host login for {owner}. Check gh auth status on the worker.")
