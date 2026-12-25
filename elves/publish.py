"""Publish one independently reviewed commit. No GitHub credentials in the workspace."""
from __future__ import annotations
import base64, os, re, shlex, shutil, stat, subprocess, tempfile
from pathlib import Path
from . import github_app, intent, push, verify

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
    token = github_app.token(cfg, name, metadata_only=True) if standing(cfg) or github_app.path().exists() else None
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


def _transient(result):
    """Match Git transport errors only. Refusals and branch conflicts are final."""
    error = (result.stderr or "").lower()
    if not result.returncode or any(word in error for word in (
            "denied", "rejected", "authentication failed", "non-fast-forward", "not found")):
        return False
    return bool(re.search(r"could not resolve host|failed to connect|connection (?:reset|timed out)|"
                          r"operation timed out|early eof|remote end hung up|"
                          r"(?:returned error: |http )(?:408|500|502|503|504)\b", error))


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
    attempt = 0
    while True:
        result = subprocess.run(["git", *flags, *args], cwd=repo, env=env, capture_output=True,
                                stdin=subprocess.DEVNULL, text=True, errors="replace", timeout=push.GIT_TIMEOUT)
        if not (token and args[0] in ("ls-remote", "fetch") and _transient(result)
                and github_app.retry(attempt, "repository read failed")):
            return result
        attempt += 1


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
    attempt = 0
    while True:
        sent = _git(stage, "push", "--porcelain", url, oid + ":" + ref, token=token)
        # A lost acknowledgement may hide success. Never replay on an unreadable ref.
        head = _git(stage, "ls-remote", "--refs", url, ref, token=token)
        if not head.returncode and head.stdout.strip() == oid + "\t" + ref:
            return f"Pushed and verified {target} at {oid}."
        if not head.returncode and _transient(sent) and github_app.retry(attempt, "push interrupted"):
            attempt += 1
            continue
        if sent.returncode:
            raise PublishError("GitHub rejected the push or could not be reached. Check App access, "
                               "branch rules and remote history. No force push was attempted.")
        raise PublishError("Could not verify the reviewed commit on GitHub. Retry to confirm the branch.")

def instruction(cfg, text):
    """Only submitted text can request publication. No model output or attachment is authority."""
    return intent.resolve(github_app.owner(cfg), text)[1]


def requested(cfg, text):
    return intent.resolve(github_app.owner(cfg), text)[0]


def standing(cfg, lan=False):
    settings = cfg["push"]
    return bool(settings.get("github_app") and settings.get("prompt_targets")
                and (not lan or settings.get("lan_prompt_targets")))


def prompt_target(cfg, text, *, preview=False):
    """Use one interpretation for the draft preview and the final submission."""
    owner = github_app.owner(cfg)
    requested, found = intent.resolve(owner, text)
    if not found:
        if requested:
            raise PublishError("Push requested. Enter one GitHub destination as owner/repo@branch or select Keep local.")
        return None
    name, branch = found
    repo = f"{owner}/{name}"
    if preview and branch:
        # Explicit drafts need no GitHub access until submission.
        target = f"{repo}@{branch}"
    else:
        confirmed = suggest(cfg, repo)
        target = confirmed if not branch else confirmed.split("@")[0] + "@" + branch
    destination(cfg, target)
    return target


def intake(cfg, text, fields, *, lan=False, local=False):
    """Resolve and check the destination before any work is queued."""
    if not cfg["push"].get("github_app") or (lan and not cfg["push"].get("lan_prompt_targets")):
        return
    target = fields.get("push_target")
    keep = standing(cfg, lan)
    if local:
        fields.update(push_target=None, push_mode="local", studio_service=None)
        return
    if keep and not target:
        target = prompt_target(cfg, text)
    elif keep and target:
        name, _ = destination(cfg, target)
        github_app.installation(cfg, name)
    if target:
        destination(cfg, target)
        if fields.get("tier", "auto") not in ("auto", "agent"):
            raise PublishError("A GitHub push requires Auto or Agent. Choose Keep local to skip publishing.")
        fields.update(tier="agent", push_target=target)
        if keep:
            fields["push_mode"] = "standing"
        from . import studio
        fields["studio_service"] = studio.request(cfg, text, target)


def revise(cfg, task, fields, *, local=False, retry=False, automatic=False):
    """Keep trusted push intent across changes, but never inherit a previous review."""
    if not standing(cfg) or task["tier"] == "job" or task["source"] == "panzer-repair":
        return
    if not retry and not local and not automatic and not {"push_target", "prompt", "criteria", "tier"} & fields.keys():
        return
    text = fields.get("prompt", task["prompt"])
    old = task["push_target"] or task["publish_target"]
    target = fields.get("push_target")
    if local or (not automatic and not target and task["push_mode"] == "local"):
        intake(cfg, text, fields, local=True)
        return
    if automatic and task["push_mode"] == "local":
        fields["push_mode"] = None
    if old and (not target or target == old) and text != task["prompt"]:
        if intent.local(text):
            intake(cfg, text, fields, local=True)
            return
        requested, found = intent.resolve(github_app.owner(cfg), text)
        if requested:
            name, branch = destination(cfg, old)
            if not found or found[0].lower() != name.lower() or (found[1] and found[1] != branch):
                raise PublishError("The new prompt conflicts with the saved destination. Change the push target or select Keep local.")
    fields["push_target"] = target or old
    fields.setdefault("tier", task["tier"])
    intake(cfg, text, fields)
    if not fields.get("push_target") and retry and "No push authorized" in (task["last_error"] or ""):
        raise PublishError("This task needs a push target. Enter owner/repo@branch or select Keep local.")
    if (fields.get("push_target") == old and task["studio_service"] and text == task["prompt"]):
        fields["studio_service"] = task["studio_service"]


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
