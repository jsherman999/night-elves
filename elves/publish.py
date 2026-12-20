"""Publish one independently reviewed commit. No GitHub credentials in the workspace."""
from __future__ import annotations
import base64, os, re, shlex, shutil, stat, subprocess, tempfile
from pathlib import Path
from . import github_app, push, verify

class PublishError(ValueError):
    """A publish failure safe for the web UI."""

OID = re.compile("[0-9a-f]{40}")
STAGE = re.compile(r"review-[a-z0-9_]+")
REPO = re.compile(r"(?<![\w./@-])(?:(?:https://)?github\.com/|git@github\.com:)?"
                  r"([A-Za-z0-9-]+)/([A-Za-z0-9_][A-Za-z0-9._-]*)", re.I)


def destination(cfg, target):
    target = push.validate(target, "agent")
    if not target:
        raise PublishError("Choose a repository and branch.")
    repo, branch = target.split("@")
    owner, name = repo.split("/")
    if owner.lower() != github_app.owner(cfg).lower():
        raise PublishError("The destination must belong to the configured GitHub account.")
    return name, branch


def suggest(cfg, prompt):
    """Return a suggestion, never an authorization. No guess between multiple sources."""
    login = github_app.owner(cfg)
    matches = {repo.rstrip(".").removesuffix(".git") for owner, repo in REPO.findall(prompt)
               if owner.lower() == login.lower()}
    if len(matches) != 1:
        raise PublishError("Enter the exact owner/repository@branch when there is no unique repository.")
    name = matches.pop()
    destination(cfg, f"{login}/{name}@main")
    # Only query the configured GitHub account. Do not publish or store anything.
    token = github_app.token(cfg, name, metadata_only=True) if github_app.path().exists() else None
    result = github_app.api(f"/repos/{login}/{name}", token)
    if result.get("full_name", "").lower() != f"{login}/{name}".lower():
        raise PublishError("GitHub could not confirm this repository.")
    target = f"{result['full_name']}@{result.get('default_branch') or ''}"
    destination(cfg, target)
    return target


def _inspect(cfg, root, folder, env):
    repo = (root / folder).resolve()
    if repo != root and root not in repo.parents:
        return None
    config = push._config(repo, root)
    if config is None or config.is_symlink() or not config.is_file():
        return None
    # Only sandboxed Git may read the agent's repository, hooks or configuration.
    # Git's personal ignore file lives under ~/.config, which the sandbox denies.
    # Its warning would pollute the status output, and user rules could hide files.
    env = dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    cmd = ("cd " + shlex.quote(str(repo)) + " && "
           "git config --local --no-includes --get-all remote.origin.url && "
           "git symbolic-ref --short HEAD && git rev-parse --verify HEAD && "
           "git -c core.fsmonitor=false -c core.excludesFile=/dev/null "
           "-c core.attributesFile=/dev/null status --porcelain --untracked-files=normal")
    code, out = verify.run_check(cmd, root, env, 60, verify.secrets(cfg))
    lines = out.strip().splitlines()
    if code or len(lines) != 3 or not OID.fullmatch(lines[2]):
        return None
    origin = push.GITHUB.fullmatch(lines[0])
    if not origin:
        return None
    return (f"{origin[1]}/{origin[2]}".lower(), lines[1], lines[2])


def candidate(cfg, work, target, answer, env):
    """Identify a single clean clone and pin the commit before checks and review."""
    _, branch = destination(cfg, target)
    requests = push.requests(answer)
    if len(requests) > 1 or (requests and requests[0][1] != branch):
        raise PublishError("Expected a single PUSH line for the approved branch.")
    root = work.resolve()
    folders = [requests[0][0]] if requests else [
        p.name for p in root.iterdir() if not p.is_symlink() and (p / ".git").exists()]
    if len(folders) > 32:
        raise PublishError("Specify the approved clone in one PUSH line.")
    matches = []
    for folder in folders:
        found = _inspect(cfg, root, folder, env)
        if found and found[:2] == (target.split("@")[0].lower(), branch):
            matches.append((folder, found[2]))
    if len(matches) != 1:
        raise PublishError("Commit all changes in one clean clone on the approved branch. "
                           "Include PUSH: <clone folder> <branch> in the final reply.")
    return matches[0]


def store():
    return github_app.path().parent / "publish"


def discard(saved):
    if saved and STAGE.fullmatch(saved):
        shutil.rmtree(store() / saved, ignore_errors=True)


def _git(repo, *args, token=None):
    # No user helpers, url rewrites, inherited headers, askpass, hooks or redirects.
    env = {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "https" if token else "file"}
    flags = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", "transfer.fsckObjects=true", "-c", "http.followRedirects=false",
             "-c", "credential.helper="]
    if token:
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env["ELVES_HTTP_AUTH"] = "Authorization: Basic " + auth
        flags.append("--config-env=http.https://github.com/.extraHeader=ELVES_HTTP_AUTH")
    return subprocess.run(["git", *flags, *args], cwd=repo, env=env, capture_output=True,
                          stdin=subprocess.DEVNULL, text=True, errors="replace", timeout=push.GIT_TIMEOUT)


def freeze(cfg, work, target, answer, env, checked):
    """Import a bundle into a private bare repository. Never reuse mutable task files on retry."""
    if candidate(cfg, work, target, answer, env) != checked:
        raise PublishError("The clone changed during checks or review. Review the new commit.")
    folder, oid = checked
    _, branch = destination(cfg, target)
    ref = "refs/heads/" + branch
    root = work.resolve()
    store().mkdir(parents=True, mode=0o700, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="review-", dir=store()))
    try:
        with tempfile.TemporaryDirectory(dir=root, prefix=".publish-") as tmp:
            bundle = Path(tmp) / "review.bundle"
            cmd = shlex.join(["git", "-C", str(root / folder), "bundle", "create", str(bundle), ref])
            code, _ = verify.run_check(cmd, root, env, push.GIT_TIMEOUT, verify.secrets(cfg))
            if code or bundle.is_symlink() or not bundle.is_file():
                raise PublishError("Cannot bundle the reviewed branch. Use a full clone.")
            # Copy only a regular bundle file into trusted storage before invoking host Git.
            fd = os.open(bundle, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as src, (stage / "review.bundle").open("xb") as out:
                if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                    raise PublishError("Invalid Git bundle.")
                shutil.copyfileobj(src, out)
        if (_git(stage, "init", "-q", "--bare", "--template=").returncode or
                _git(stage, "fetch", "-q", "--no-tags", str(stage / "review.bundle"),
                     ref + ":refs/heads/reviewed").returncode):
            raise PublishError("Cannot import the reviewed commit. Use a full clone with its history.")
        (stage / "review.bundle").unlink()
        if _git(stage, "rev-parse", "refs/heads/reviewed^{commit}").stdout.strip() != oid:
            raise PublishError("The bundled commit differs from the reviewed commit.")
        return stage.name
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def send(cfg, target, oid, saved):
    if not cfg["push"].get("github_app"):
        raise PublishError("GitHub App publishing is disabled.")
    name, branch = destination(cfg, target)
    if not OID.fullmatch(oid or "") or not STAGE.fullmatch(saved or ""):
        raise PublishError("Invalid reviewed commit record.")
    stage = store() / saved
    if (stage.is_symlink() or not stage.is_dir() or
            _git(stage, "rev-parse", "refs/heads/reviewed^{commit}").stdout.strip() != oid):
        raise PublishError("The saved commit is missing or changed. A new review is required.")
    url = push.DEST.format(owner=github_app.owner(cfg), name=name)
    ref = "refs/heads/" + branch
    token = github_app.token(cfg, name)
    sent = _git(stage, "push", "--porcelain", url, oid + ":" + ref, token=token)
    # Always check the server, including an earlier success followed by a lost acknowledgement.
    head = _git(stage, "ls-remote", "--refs", url, ref, token=token)
    if head.returncode or head.stdout.strip() != oid + "\t" + ref:
        if sent.returncode:
            raise PublishError("GitHub rejected the push or could not be reached. Check App access, "
                               "branch rules and remote history. No force push was attempted.")
        raise PublishError("Could not verify the reviewed commit on GitHub. Retry to confirm the branch.")
    return f"Pushed and verified {target} at {oid}."

# Only a direct imperative in the submitted text is authority. Never inspect files,
# pasted code, transcripts, agent responses or saved results for authorization.
_DIRECT = re.compile(
    r"(?im)(?:^|[.!;]\s+|\b(?:and|then)\s+)[ \t]*(?:please\s+)?push\s+"
    r"(?:(?:the|my|all|these|your|this|it|app|code|work|project|everything|changes|fix|fixes|"
    r"commits?|results?|files?|with|a|readme(?:\.md)?)\s+){0,10}to\s+"
    r"(?:(?:https://)?github\.com/|git@github\.com:)?"
    r"(?P<owner>[a-z0-9-]+)/(?P<repo>[a-z0-9_][a-z0-9._-]*?)"
    r"(?:@(?P<branch>[a-z0-9_][a-z0-9._/-]*?))?/?"
    r"(?=[.,!;]?(?:[ \t]*(?:$|\n)|\s+(?:and|then)\s)|[.!;]\s)")
_AMBIGUOUS = re.compile(r"(?i)\b(?:not|never|no|don['’]?t|cannot|avoid|unless|if|without|"
                        r"example|quote|instead|except|read[- ]only|dry[- ]run)\b|[?`]|^\s*>", re.M)


def instruction(cfg, text):
    """Return an unambiguous owned repo and optional exact branch, without network I/O."""
    if _AMBIGUOUS.search(text) or len(re.findall(r"\bpush\b", text, re.I)) != 1:
        return None
    m = _DIRECT.search(text)
    if not m or m["owner"].lower() != github_app.owner(cfg).lower():
        return None
    name = m["repo"].removesuffix(".git")
    # Exclude other named GitHub targets, including a source repository.
    for owner, repo in REPO.findall(text):
        if (owner.lower() != m["owner"].lower()
                or repo.rstrip(".").removesuffix(".git").lower() != name.lower()):
            if owner.lower() == m["owner"].lower() or re.search(
                    r"(?i)github\.com[/:]" + re.escape(owner + "/" + repo), text):
                return None
    if re.search(r"(?i)\b(branch|pull request|fork)\b", text) and not m["branch"]:
        return None
    return name, m["branch"]


def intake(cfg, text, fields, *, lan=False):
    """Apply the Studio's opt-in policy at intake only. Manual authorization takes precedence."""
    settings = cfg["push"]
    if not settings.get("github_app") or fields.get("tier", "auto") not in ("agent", "auto"):
        return
    target = fields.get("push_target")
    if lan and not settings.get("lan_prompt_targets"):
        return
    if not target and settings.get("prompt_targets"):
        found = instruction(cfg, text)
        if found:
            name, branch = found
            confirmed = suggest(cfg, f"{github_app.owner(cfg)}/{name}")
            target = confirmed if not branch else confirmed.split("@")[0] + "@" + branch
    if target:
        destination(cfg, target)
        fields.update(tier="agent", push_target=target)
        from . import studio
        fields["studio_service"] = studio.request(cfg, text, target)


def prepare(cfg, work, target, env):
    """Provision a full clone or an unborn branch. Only host Git ever sees a token."""
    name, branch = destination(cfg, target)
    owner = github_app.owner(cfg)
    url = push.DEST.format(owner=owner, name=name)
    work = Path(work).resolve()
    folder = work / name
    gitdir = work / (name + ".gitdir")
    if folder.is_symlink() or gitdir.is_symlink():
        raise PublishError("Invalid checkout location.")
    if folder.exists() or gitdir.exists():
        # Keep in-progress edits on later attempts. Check origin and HEAD again on acceptance.
        if (folder / ".git").is_file() and gitdir.is_dir():
            return name
        raise PublishError("Checkout location occupied. Existing work was preserved.")
    store().mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store()) as tmp, tempfile.TemporaryDirectory(dir=work) as transfer:
        host = Path(tmp)
        token = github_app.token(cfg, name, read_only=True)
        heads = _git(host, "ls-remote", "--symref", url, "HEAD", "refs/heads/*", token=token)
        if heads.returncode:
            raise PublishError("Could not read the approved repository with the GitHub App.")
        base = "HEAD"
        if any(line.endswith("\trefs/heads/" + branch) for line in heads.stdout.splitlines()):
            base = "refs/heads/" + branch
        out = Path(transfer) / "source.bundle"
        prefix = ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper="]
        commands = [prefix + ["init", "--quiet", "--template=", "--initial-branch=" + branch,
                              "--separate-git-dir=" + str(gitdir), name],
                    prefix + ["-C", name, "remote", "add", "origin", url]]
        if heads.stdout.strip():
            if (_git(host, "init", "--bare", "--template=", "-q").returncode or
                    _git(host, "fetch", "--no-tags", url, base + ":refs/heads/source", token=token).returncode or
                    _git(host, "bundle", "create", "source.bundle", "refs/heads/source").returncode):
                raise PublishError("Could not prepare the approved GitHub history.")
            with out.open("xb") as dest, (host / "source.bundle").open("rb") as source:
                shutil.copyfileobj(source, dest)
            commands += [prefix + ["-C", name, "fetch", "--quiet", str(out), "refs/heads/source"],
                         prefix + ["-C", name, "reset", "--hard", "FETCH_HEAD"]]
        code, _ = verify.run_check(" && ".join(map(shlex.join, commands)), work,
                                   dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"),
                                   push.GIT_TIMEOUT, verify.secrets(cfg))
        if code != 0:
            raise PublishError("Could not create the sandbox checkout.")
    return name


def confirm_head(cfg, target, oid, saved):
    """A service retry may only install the already-published tip. Never push it again."""
    name, branch = destination(cfg, target)
    if not STAGE.fullmatch(saved or "") or not OID.fullmatch(oid or ""):
        raise PublishError("Invalid reviewed commit record.")
    stage = store() / saved
    if stage.is_symlink() or not stage.is_dir():
        raise PublishError("The reviewed commit is missing.")
    url = push.DEST.format(owner=github_app.owner(cfg), name=name)
    token = github_app.token(cfg, name, read_only=True)
    ref = "refs/heads/" + branch
    head = _git(stage, "ls-remote", "--refs", url, ref, token=token)
    if head.returncode or head.stdout.strip() != oid + "\t" + ref:
        raise PublishError("GitHub no longer confirms this commit. Check the current branch.")
