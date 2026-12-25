"""Host-only GitHub App registration, installation discovery and single-repo credentials."""
from __future__ import annotations
import base64, json, logging, os, re, stat, subprocess, tempfile, time
from contextlib import contextmanager
from contextvars import ContextVar
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

PERMISSIONS = {"contents": "write", "workflows": "write"}
RETRY_DELAYS = (1, 2)
_report = ContextVar("github_retry_report", default=None)


@contextmanager
def report_retries(report):
    """Attach safe retry events to the current soak without mixing concurrent tasks."""
    token = _report.set(report)
    try:
        yield
    finally:
        _report.reset(token)


def retry(attempt, reason, after=None):
    """Back off briefly. Never log a URL, response body or exception text."""
    if attempt >= len(RETRY_DELAYS):
        return False
    delay = RETRY_DELAYS[attempt]
    if after is not None:
        # A longer or date-based Retry-After must not be shortened to fit our budget.
        if not re.fullmatch(r"[0-5]", after.strip()):
            return False
        delay = max(delay, int(after))
    message = f"GitHub {reason}. Retrying in {delay}s (attempt {attempt + 2} of {len(RETRY_DELAYS) + 1})."
    logging.getLogger(__name__).warning(message)
    if report := _report.get():
        report(message)
    time.sleep(delay)
    return True


class AppError(ValueError):
    """Safe to display. Never include response bodies, credentials or callback URLs."""


def path() -> Path:
    return Path.home() / ".config" / "night-elves" / "github-app.json"


def owner(cfg):
    login = cfg["github"]["owner"]
    if not login or [str(n).lower() for n in cfg["push"]["owners"]] != [login.lower()]:
        raise AppError("Set push.owners to just the configured GitHub owner.")
    return login


def manifest(cfg):
    login = owner(cfg)
    base = cfg["web"]["public_url"].rstrip("/")
    url = urlsplit(base)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.path):
        raise AppError("Set web.public_url to the authenticated HTTPS site.")
    return {
        "name": f"Night Elves {login}"[:34], "public": False,
        "description": f"Publish reviewed Night Elves commits to {login}'s approved repositories.",
        "url": base + "/github", "redirect_url": base + "/github/created",
        "setup_url": base + "/github/installed", "setup_on_update": True,
        "hook_attributes": {"active": False, "url": base + "/github/events"},
        "request_oauth_on_install": False, "default_events": [],
        "default_permissions": PERMISSIONS,
    }


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(route, token=None, body=None):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "night-elves",
               "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request("https://api.github.com" + route, headers=headers,
                  data=None if body is None else json.dumps(body).encode())
    # Never replay a one-use App registration or an arbitrary write.
    replay = body is None or re.fullmatch(r"/app/installations/\d+/access_tokens", route)
    opener = build_opener(_NoRedirect)
    attempt = 0
    while True:
        try:
            with opener.open(req, timeout=8 if replay else 20) as response:
                data = json.load(response)
                if not isinstance(data, dict):
                    raise ValueError
                return data
        except HTTPError as exc:
            exc.close()
            after = (exc.headers or {}).get("Retry-After")
            transient = exc.code in (408, 429, 500, 502, 503, 504)
            if not (replay and transient and retry(attempt, f"HTTP {exc.code}", after)):
                msg = {401: "Check the App key and Studio clock.", 403: "Check App permissions.",
                       404: "Check the App installation and selected repositories.",
                       422: "Check the repository selection and App permissions."}.get(exc.code, "Try again.")
                raise AppError(f"GitHub returned HTTP {exc.code}. {msg}") from None
        except (OSError, ValueError, HTTPException):
            if not replay or not retry(attempt, "connection or response failed"):
                raise AppError("GitHub is unreachable or sent an invalid response.") from None
        attempt += 1


def _identity(cfg, data):
    if (data.get("owner", {}).get("login", "").lower() != owner(cfg).lower()
            or not re.fullmatch("[a-zA-Z0-9-]+", data.get("slug", ""))
            or not isinstance(data.get("id"), int) or data.get("public") is True):
        raise AppError("This App does not belong to the configured personal account.")


def register(cfg, code):
    dest = path()
    if dest.exists():
        raise AppError("An App is already configured on this Studio.")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", code):
        raise AppError("Invalid App registration code.")
    data = api(f"/app-manifests/{code}/conversions", body={})
    _identity(cfg, data)
    if not data.get("pem", "").startswith("-----BEGIN ") or not data.get("client_id"):
        raise AppError("Registration did not return a private key and client ID.")
    # Do not persist the OAuth secret, webhook secret, or installation tokens.
    record = {k: data[k] for k in ("id", "slug", "client_id", "pem")}
    record["owner"] = {"login": owner(cfg)}
    try:
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=dest.parent, delete=False) as f:
            try:
                json.dump(record, f)
                f.flush()
                os.fsync(f.fileno())
                os.link(f.name, dest)  # atomic create, never replace a live key
            finally:
                Path(f.name).unlink(missing_ok=True)
    except OSError:
        raise AppError("Could not save the App key. Check the Studio's private settings directory.") from None
    return record["slug"]


def load(cfg):
    try:
        fd = os.open(path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise AppError("The GitHub App key must be private to the Studio account.")
            record = json.loads(f.read(32768))
            _identity(cfg, record)
            if not record.get("client_id") or not record.get("pem"):
                raise AppError("Incomplete App registration.")
            return record
    except FileNotFoundError:
        raise AppError("Create and install the Night Elves GitHub App on the signed-in site.") from None
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        raise AppError("Cannot read the GitHub App registration on this Studio.") from None


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=")


def jwt(record):
    now = int(time.time())
    claims = {"iat": now - 60, "exp": now + 540, "iss": record["client_id"]}
    msg = _b64(b'{"alg":"RS256","typ":"JWT"}') + b"." + _b64(json.dumps(claims).encode())
    try:
        # OpenSSL reads an inherited file descriptor, never a key in argv or the environment.
        with tempfile.TemporaryFile(dir=path().parent) as key:
            key.write(record["pem"].encode("ascii"))
            key.seek(0)
            signature = subprocess.run(
                ["/usr/bin/openssl", "dgst", "-sha256", "-sign", f"/dev/fd/{key.fileno()}"],
                pass_fds=(key.fileno(),), input=msg, capture_output=True, timeout=10,
                check=True, env={"PATH": "/usr/bin:/bin"}).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AppError("Cannot sign in with this GitHub App key.") from None
    return (msg + b"." + _b64(signature)).decode("ascii")


def installation(cfg, repo=None):
    """Resolve on GitHub. Never trust an installation ID from a browser or agent."""
    record = load(cfg)
    login = owner(cfg)
    if repo and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", repo):
        raise AppError("Invalid repository.")
    route = f"/repos/{login}/{repo}/installation" if repo else f"/users/{login}/installation"
    signed = jwt(record)
    info = api(route, signed)
    if (info.get("account", {}).get("login", "").lower() != login.lower()
            or info.get("app_id") != record["id"] or not isinstance(info.get("id"), int)
            or info.get("suspended_at")):
        raise AppError("The installation is suspended or belongs to a different owner or App.")
    if not PERMISSIONS.items() <= info.get("permissions", {}).items():
        raise AppError("Approve Contents and Workflows write access for the GitHub App.")
    return signed, info


def token(cfg, repo, *, metadata_only=False, contents_only=False, read_only=False):
    signed, info = installation(cfg, repo)
    permissions = {"contents": "write"} if contents_only else PERMISSIONS
    if read_only:
        permissions = {"contents": "read"}
    grant = api(f"/app/installations/{info['id']}/access_tokens", signed,
                {"repositories": [repo], "permissions": {"metadata": "read"} if metadata_only else permissions})
    access = grant.get("token")
    if not isinstance(access, str) or not access:
        raise AppError("GitHub did not issue a repository token.")
    return access
