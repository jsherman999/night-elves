"""Configure and verify the local Studio services without running the user's queue."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import secrets
import sqlite3
import subprocess
import tempfile
from urllib.request import urlopen

from elves import backends, config, db, dispatcher

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
STATE = HOME / ".night-elves"
MODEL = "studio-nano/mistral-5-nano"


def install_files():
    STATE.mkdir(mode=0o700, exist_ok=True)
    examples = [ROOT / "config.example.toml", *sorted(ROOT.glob("*.example.json"))]
    for src in examples:
        target = STATE / src.name.replace(".example", "")
        if not target.exists():
            with target.open("xb") as out:
                out.write(src.read_bytes())
            print("Installed", target)
    env = STATE / "env"
    if not env.exists():
        with os.fdopen(os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write(f"export ELVES_TOKEN={secrets.token_urlsafe(32)}\n")
        print("Generated a private dashboard token in", env)


def check(cfg):
    roles, servers = cfg["roles"], cfg["backends"]
    expected = dict(local="nano", local_agent="nano_agent", local_vision="nano_vision",
                    precision_vision="nano_vision", classifier="qwen4", local_review="qwen4",
                    vision_fallback="qwen4", local_fallback="qwen4", small_agent_trial="inkling_trial",
                    local_research_trial="", local_agent_trial="")
    for role, name in expected.items():
        if roles[role] != name or (name and (name not in servers or not servers[name].get("enabled", True))):
            raise SystemExit(f"Expected roles.{role} = {name!r}. Merge the Studio examples first.")
    if not all(servers[key].get("vision") for key in ("nano_vision", "qwen4")):
        raise SystemExit("Enable vision for nano_vision and qwen4")
    if servers["nano"].get("check_with") != "qwen4":
        raise SystemExit("Expected nano.check_with = qwen4")
    for name, port, model, ctx in (("nano_agent", 18947, MODEL, 65536),
                                   ("inkling_trial", 8766, "inkling/inkling-2-mini-metal", 131072),
                                   ("qwen4", 18946, "qwen4/qwen4-35b-a3b", 65536)):
        backend = servers[name]
        base = f"http://127.0.0.1:{port}/v1"
        provider, mid = model.split("/", 1)
        if name != "qwen4":
            argv = backend["argv"]
            oc = json.loads(Path(backend["env"]["OPENCODE_CONFIG"]).expanduser().read_text())
            p = oc["providers"][provider]
            if (argv[argv.index("-m")+1] != model or oc["model"] != MODEL
                    or p["settings"]["baseURL"] != base or p["models"][mid]["limit"]["context"] != ctx):
                raise SystemExit(f"Check the {name} OpenCode model, URL and context.")
        for key in {"nano_agent": ("nano", "nano_vision"), "qwen4": ("qwen4",)}.get(name, ()):
            if servers[key]["base_url"] != base or servers[key]["model"] != mid:
                raise SystemExit(f"Check {key} in config.toml")
        with urlopen(base + "/models", timeout=15) as response:
            if mid not in [entry["id"] for entry in json.load(response)["data"]]:
                raise SystemExit(f"{base} does not offer {mid}")
        print("Verified", model, base)


def smoke(cfg):
    """Use the installed worker with isolated paths and no hosted backends or push targets."""
    with tempfile.TemporaryDirectory(prefix="night-elves-test-") as tmp:
        root = Path(tmp)
        cfg["paths"] = {k: str(root / k) for k in cfg["paths"]}
        cfg["backends"] = {k: cfg["backends"][k] for k in ("nano", "nano_vision", "qwen4",
                                                             "nano_agent", "inkling_trial")}
        cfg["roles"].update(agent="", agent_plan="", agent_review="", agent_handoff="", stand_in="")
        cfg["push"]["owners"] = []
        conn = db.connect(cfg["paths"]["db"])
        tid = db.add_task(conn, "Use Python in the workspace to sum the squares of 3 and 4. "
                          "Write the decimal result to answer.txt. Run a check of the saved file. "
                          "Work offline and leave other files alone.", tier="agent")
        dispatcher.Night(cfg, conn, backends.build(cfg)).run(max_tasks=1)
        task = db.get(conn, tid)
        conn.close()
        work = Path(cfg["paths"]["work"]) / str(tid)
        if (task["status"] != "done" or task["backend"] != "nano_agent"
                or (work / "answer.txt").read_text().strip() != "25"):
            raise SystemExit(f"Nano test failed. {task['last_error'] or task['status']}")
        session = work / ".cache/data/opencode/opencode.db"
        oc = sqlite3.connect(session.as_uri() + "?mode=ro", uri=True)
        observed = oc.execute("SELECT DISTINCT json_extract(data, '$.model.providerID'), "
                              "json_extract(data, '$.model.id') FROM session_message "
                              "WHERE type='assistant'").fetchall()
        oc.close()
        if observed != [tuple(MODEL.split("/"))]:
            raise SystemExit(f"Unexpected OpenCode session models {observed!r}")
        print("Passed the dispatcher check, file check and OpenCode session check for", MODEL)


def install_agents():
    folder = HOME / "Library/LaunchAgents"
    folder.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    for src in sorted((ROOT / "launchd").glob("com.nightelves.*.plist")):
        dst = folder / src.name
        if not dst.exists():
            template = plistlib.loads(src.read_bytes())
            if src.stem != "com.nightelves.web":
                template["ProgramArguments"][0] = str(ROOT / "scripts/nightly.sh")
            for key in ("StandardOutPath", "StandardErrorPath"):
                template[key] = str(STATE / Path(template[key]).name)
            with dst.open("xb") as out:
                plistlib.dump(template, out)
        else:
            print("Keeping existing", dst)
        if subprocess.call(["launchctl", "print", f"{domain}/{src.stem}"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
            subprocess.run(["launchctl", "bootstrap", domain, str(dst)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launchd", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    install_files()
    cfg = config.load(str(STATE / "config.toml"))
    check(cfg)
    if args.smoke:
        smoke(cfg)
    if args.launchd:
        install_agents()
