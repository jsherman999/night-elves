"""Install a host-configured Node service from the exact reviewed GitHub revision."""
from __future__ import annotations

import errno
import http.client
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import publish

NODE = "/opt/homebrew/bin/node"
NPM = "/opt/homebrew/bin/npm"
PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_START = re.compile(r"(?i)(?:^|[.!;,]\s*|\b(?:and|then)\s+)(?:please\s+)?"
                    r"(?:start|run|install|deploy|keep|leave)\s+(?:the\s+)?"
                    r"(?:[a-z0-9_-]+\s+){0,5}(?:on|to)\s+(?:the\s+|my\s+)?(?:mac\s+)?studio\b")


class ServiceError(ValueError):
    pass


def request(cfg, prompt, target):
    if (re.search(r"(?i)\b(?:not|never|no|don['’]?t|cannot|avoid|unless|if|without|"
                  r"example|quote|instead|except|read[- ]only|dry[- ]run)\b|[?`]|^\s*>", prompt, re.M)
            or not _START.search(prompt)):
        return None
    for key, profile in cfg.get("services", {}).items():
        if target == profile["target"]:
            return key
    return None


def validate(cfg):
    targets = set()
    for key, p in cfg["services"].items():
        if not cfg["push"]["github_app"] or not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", key):
            raise ServiceError("Studio services require a name and the GitHub App.")
        target = p.get("target")
        publish.destination(cfg, target)
        if target in targets:
            raise ServiceError("Choose only one service per repository and branch.")
        targets.add(target)
        entries, checks, expect = (p.get(k, []) for k in ("entries", "checks", "expect"))
        if (not 1 <= len(entries) <= 8 or len(entries) != len(checks) or len(checks) != len(expect)
                or not re.fullmatch("[A-Z][A-Z0-9_]*_DATA_DIR", p.get("data_env", ""))):
            raise ServiceError("Set entries, checks, expect and data_env for the Studio service.")
        for entry, url, marker in zip(entries, checks, expect):
            if (not re.fullmatch(r"(?:[\w-]+/)*[\w-]+\.[cm]?js", entry)
                    or not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/[\w./-]*", url)
                    or not 1024 <= urlsplit(url).port <= 65535 or not marker):
                raise ServiceError("Use Node entry files and loopback HTTP health checks.")


def _snapshot(stage, oid, dest):
    # No checkout hooks, shell scripts, Git filters or symlinks from the workspace.
    if (not publish.OID.fullmatch(oid) or not publish.STAGE.fullmatch(stage.name) or
            stage.is_symlink() or publish._git(stage, "rev-parse", "refs/heads/reviewed^{commit}").stdout.strip() != oid):
        raise ServiceError("Reviewed snapshot unavailable.")
    tree = publish._git(stage, "ls-tree", "-rz", oid)
    if tree.returncode or any(not item.startswith(("100644 blob ", "100755 blob "))
                              for item in tree.stdout.split("\0") if item):
        raise ServiceError("Studio service source must contain only ordinary files.")
    if (publish._git(stage, "read-tree", oid).returncode or
            publish._git(stage, "--work-tree=" + str(dest), "checkout-index", "-a").returncode):
        raise ServiceError("Could not extract the reviewed commit.")
    # Install outside the checkout with no repository npm configuration, hooks or user credentials.
    with tempfile.TemporaryDirectory(prefix="elves-npm-") as tmp:
        scratch = Path(tmp)
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(dest / name, scratch / name)
        lock = json.loads((scratch / "package-lock.json").read_text())
        if not lock.get("packages") or (dest / "node_modules").exists():
            raise ServiceError("Provide an npm lockfile and omit node_modules.")
        for name, spec in lock["packages"].items():
            if name and (not re.fullmatch(r"(?:node_modules/(?:@[\w.-]+/)?[\w.-]+/)*node_modules/(?:@[\w.-]+/)?[\w.-]+", name)
                         or not spec.get("resolved", "").startswith("https://registry.npmjs.org/")
                         or not spec.get("integrity", "").startswith("sha512-")):
                raise ServiceError("Use integrity-pinned npm registry dependencies.")
        result = subprocess.run([NPM, "ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund",
                                 "--no-bin-links", "--fetch-retries=1"], cwd=tmp, timeout=180,
                                capture_output=True, env={"PATH": PATH, "HOME": tmp, "TMPDIR": tmp,
                                                          "NPM_CONFIG_USERCONFIG": "/dev/null"})
        if result.returncode:
            raise ServiceError("Locked npm installation failed.")
        if (scratch / "node_modules").is_dir():
            shutil.move(scratch / "node_modules", dest / "node_modules")


def _plist(label, entry, dest, data, data_env, log):
    return plistlib.dumps(dict(
        Label=label, RunAtLoad=True, KeepAlive=True, ThrottleInterval=10, Umask=0o077,
        WorkingDirectory=str(dest),
        ProgramArguments=["/usr/bin/env", "-i", "PATH=" + PATH, "HOME=" + str(data),
                          data_env + "=" + str(data), NODE, "--permission", "--allow-net",
                          "--allow-fs-read=" + str(dest), "--allow-fs-read=" + str(data),
                          "--allow-fs-write=" + str(data), str(dest / entry)],
        StandardOutPath=str(log), StandardErrorPath=str(log)))


def _launch(*args, check=True):
    result = subprocess.run(["/bin/launchctl", *args], timeout=25, capture_output=True, text=True)
    if check and result.returncode:
        raise ServiceError("launchd could not " + args[0] + " the Studio service.")
    return result


def _bootstrap(domain, path):
    # bootout returns before launchd releases the old label. A replacement or
    # rollback can briefly get EIO even though the new plist is valid.
    for attempt in range(21):
        result = _launch("bootstrap", domain, str(path), check=False)
        if result.returncode == 0:
            return
        if result.returncode != errno.EIO or attempt == 20:
            raise ServiceError(f"launchd could not load {path.name} (exit {result.returncode}).")
        time.sleep(.25)


def _responds(url, marker):
    u = urlsplit(url)
    conn = http.client.HTTPConnection("127.0.0.1", u.port, timeout=2)
    try:
        conn.request("GET", u.path)
        response = conn.getresponse()
        return response.status == 200 and marker.encode() in response.read(256 * 1024)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _listens(job, url):
    info = _launch("print", job, check=False)
    pid = re.search(r"(?m)^\s*pid = (\d+)$", info.stdout)
    if not pid:
        return False
    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", pid[1], "-iTCP:" + str(urlsplit(url).port),
                             "-sTCP:LISTEN"], capture_output=True, timeout=8)
    return result.returncode == 0 and b"127.0.0.1:" in result.stdout


def _write(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
    Path(f.name).replace(path)


def install(cfg, task):
    """No agent-supplied installer. Keep the prior launch definitions for rollback."""
    key, oid, saved = (task[k] for k in ("studio_service", "publish_oid", "publish_stage"))
    validate(cfg)
    p = cfg.get("services", {}).get(key)
    if not p or key != request(cfg, task["prompt"], task["publish_target"]):
        raise ServiceError("The approved service no longer matches the task and target.")
    if not saved or not publish.STAGE.fullmatch(saved) or not oid or not publish.OID.fullmatch(oid):
        raise ServiceError("Missing approved snapshot.")
    root = Path.home() / "Library/Application Support/Night Elves/Services" / key
    data = root / "data"
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    domain = "gui/" + str(os.getuid())
    dest = Path(tempfile.mkdtemp(prefix=oid[:12] + "-", dir=root))
    try:
        _snapshot(publish.store() / saved, oid, dest)
        definitions = []
        for i, entry in enumerate(p["entries"]):
            if not (dest / entry).is_file():
                raise ServiceError("Missing service entry " + entry)
            label = f"com.nightelves.studio.{key}.{i}"
            path = agents / (label + ".plist")
            prior = path.read_bytes() if path.exists() else None
            if prior and not plistlib.loads(prior).get("WorkingDirectory", "").startswith(str(root) + "/"):
                raise ServiceError("A different launch agent owns " + label)
            new = _plist(label, entry, dest, data, p["data_env"], root / (str(i) + ".log"))
            definitions.append((path, domain + "/" + label, new, prior))
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    touched = []
    try:
        for path, job, new, prior in definitions:
            if prior:
                _launch("bootout", job, check=False)
            touched.append((path, job, prior))
            _write(path, new)
            _bootstrap(domain, path)
        for _ in range(60):
            if all(_responds(url, marker) and _listens(item[1], url)
                   for item, url, marker in zip(definitions, p["checks"], p["expect"])):
                return f"Studio service {key} running at {oid}. Verified " + ", ".join(p["checks"])
            time.sleep(1)
        raise ServiceError("Studio health checks failed. Check the service logs in " + str(root))
    except BaseException as error:
        for path, job, prior in reversed(touched):
            try:
                _launch("bootout", job, check=False)
                if prior:
                    _write(path, prior)
                    _bootstrap(domain, path)
                else:
                    path.unlink(missing_ok=True)
            except (OSError, ServiceError, subprocess.TimeoutExpired) as exc:
                error.add_note(f"Could not restore {path.name}: {exc}")
        raise
