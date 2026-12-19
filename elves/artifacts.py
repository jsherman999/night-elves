"""Files produced by agents. A workspace is untrusted, including its directory entries."""
from __future__ import annotations

import os
import re
import selectors
import stat
import subprocess
import tempfile
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .attachments import TYPES

IMAGES = {"." + k: v for k, v in TYPES.items()} | {".jpeg": "image/jpeg"}
MAX_FILES = 5000
MAX_ENTRIES = 25000
MAX_ZIP = 2 * 1024**3
MAX_IMAGE = 32 * 1024**2
MAX_PREVIEW = 256 * 1024
MAX_DIFF = 2 * 1024**2
DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
SKIP = {"node_modules", "target", "__pycache__", "venv", "coverage", "bower_components"}
PROJECT_DOTS = {".gitignore", ".editorconfig", ".python-version", ".gitattributes"}
PRIVATE = re.compile(r"^(?:credentials|secrets?|id_rsa|id_ed25519|id_ecdsa|id_dsa)(?:[._-]|$)"
                     r"|\.(?:pem|key|p12|pfx|keystore|pyc|env)$", re.I)
MARKDOWN = {".md", ".markdown", ".mdown"}
TEXT = MARKDOWN | {".txt", ".log", ".csv", ".tsv", ".json", ".py", ".js", ".css",
                   ".ts", ".sh", ".toml", ".yml", ".yaml", ".html", ".diff", ".patch"}


class LimitError(Exception):
    """Tell the user why an export cannot be produced in full."""


def allowed(name: str) -> bool:
    parts = name.split("/")
    if len(parts) > 32 or parts[0].lower() == "input":
        return False
    for part in parts:
        if (not part or part.startswith(".") and part not in PROJECT_DOTS
                or part.lower() in SKIP or part.endswith(".gitdir") or PRIVATE.search(part)
                or not part.isprintable() or "\\" in part or ":" in part):
            return False
    return True


@dataclass(frozen=True)
class File:
    name: str
    size: int

    @property
    def suffix(self):
        return Path(self.name).suffix.lower()


@dataclass
class Catalog:
    files: list[File]
    git: bool
    limited: bool = False

    @property
    def size(self):
        return sum(f.size for f in self.files)


def regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def catalog(root: Path) -> Catalog:
    """Bound the walk even for very deep, empty or dependency-heavy trees."""
    result = Catalog([], False)
    left = MAX_ENTRIES

    def visit(fd, prefix):
        nonlocal left
        with os.scandir(fd) as entries:
            for entry in entries:
                left -= 1
                if left < 0:
                    result.limited = True
                    return
                name = prefix + entry.name
                if name == ".git":
                    result.git = entry.is_dir(follow_symlinks=False)
                if not allowed(name):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        child = os.open(entry.name, DIR, dir_fd=fd)
                        try:
                            visit(child, name + "/")
                        finally:
                            os.close(child)
                        if result.limited:
                            return
                    else:
                        info = entry.stat(follow_symlinks=False)
                        if regular(info):
                            if len(result.files) >= MAX_FILES:
                                result.limited = True
                                return
                            result.files.append(File(name, info.st_size))
                except OSError:
                    result.limited = True
                    return

    try:
        fd = os.open(root, DIR)
    except OSError:
        return result
    try:
        visit(fd, "")
    finally:
        os.close(fd)
    # Put reports and tables ahead of implementation files.
    result.files.sort(key=lambda f: (f.suffix not in MARKDOWN | {".csv", ".tsv"},
                                     f.name.startswith("."), f.name.count("/"), f.name.casefold()))
    return result


@contextmanager
def open_file(root: Path, name: str):
    """Reopen each component without following links, even after a directory swap."""
    if not allowed(name):
        raise FileNotFoundError
    *dirs, leaf = name.split("/")
    fd = os.open(root, DIR)
    try:
        for part in dirs:
            child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        raw = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    info = os.fstat(raw)
    if not regular(info):
        os.close(raw)
        raise FileNotFoundError
    with os.fdopen(raw, "rb") as stream:
        yield stream, info


@contextmanager
def archive(root, listing):
    """Finish the archive before sending headers. Never silently return a partial ZIP."""
    if not listing.files:
        raise FileNotFoundError
    if listing.limited or listing.size > MAX_ZIP:
        raise LimitError("Workspace too large for a ZIP. Download individual files instead.")
    with tempfile.TemporaryFile() as out:
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as z:
            for f in listing.files:
                with open_file(root, f.name) as (src, info):
                    item = zipfile.ZipInfo(f.name)
                    item.compress_type = zipfile.ZIP_DEFLATED
                    item.external_attr = (stat.S_IFREG | (info.st_mode & 0o755)) << 16
                    with z.open(item, "w", force_zip64=True) as dst:
                        left = f.size
                        while left:
                            chunk = src.read(min(left, 1024**2))
                            if not chunk:
                                break
                            dst.write(chunk)
                            left -= len(chunk)
                        if left or src.read(1):
                            raise OSError("Workspace changed")
        size = out.tell()
        out.seek(0)
        yield out, size


def _git(root, *args):
    """Read committed trees only. Bound the output before decoding any generated patches."""
    cmd = ["git", "--no-pager", "--literal-pathspecs", "--git-dir=.git",
           "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
           "-c", "core.quotePath=false", "-c", "diff.submodule=short", *args]
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
    with subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        data = bytearray()
        deadline = time.monotonic() + 8
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(p.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise LimitError("Git took too long. Download the workspace to compare locally.")
                    chunk = os.read(p.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_DIFF:
                        raise LimitError("The diff exceeds 2 MB. Download the workspace to compare locally.")
            if p.wait(timeout=1):
                raise FileNotFoundError
        finally:
            if p.poll() is None:
                p.kill()
        return bytes(data)


def changes(root: Path, tid: int):
    """Compare every consecutive task commit with the source before the first attempt."""
    if root.is_symlink() or (root / ".git").is_symlink() or not (root / ".git").is_dir():
        raise FileNotFoundError
    history = _git(root, "log", "--first-parent", "-101", "--format=%H %s").splitlines()
    if not history:
        raise FileNotFoundError
    head = history[0].split()[0]
    marker = f"Task {tid}:".encode()
    index = 0
    while index < len(history) and history[index].partition(b" ")[2].startswith(marker):
        index += 1
    if index > 100:
        raise LimitError("More than 100 commits. Compare this workspace locally.")
    if index == len(history):
        base = _git(root, "hash-object", "-t", "tree", "--stdin").strip()
        label = "Empty workspace"
    elif len(history) > 1:
        base = history[index or 1].split()[0]
        label = base[:8].decode()
    else:
        raise FileNotFoundError
    common = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
              "--ignore-submodules=all", base.decode(), head.decode(), "--"]
    raw = _git(root, common[0], "--raw", "-z", *common[1:]).split(b"\0")
    paths = []
    for meta, name in zip(raw[::2], raw[1::2]):
        before, after = meta[1:].split()[:2]
        path = os.fsdecode(name)
        if (all(mode in (b"100644", b"100755", b"000000") for mode in (before, after))
                and allowed(path)):
            paths.append(path)
    if not paths:
        return label, head[:8].decode(), b""
    if len(paths) > MAX_FILES or sum(len(os.fsencode(s)) + 1 for s in paths) > 100000:
        raise LimitError("Too many changed files. Download the workspace to compare locally.")
    return label, head[:8].decode(), _git(root, common[0], "--binary", *common[1:], *paths)
