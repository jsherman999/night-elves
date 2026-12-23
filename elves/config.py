"""Load config.toml and fill in defaults."""
from __future__ import annotations
import copy, ipaddress, os, re, tomllib
from pathlib import Path
from urllib.parse import urlsplit

DEFAULTS = {
    "jobs": {"panzer_war": False, "panzer_repair": False, "panzer_publish": False,
             "night_elves_soak": "", "night_elves_explore": False, "night_elves_repair": False},
    "paths": {"db": "~/.night-elves/queue.db", "results": "~/.night-elves/results",
              "work": "~/.night-elves/work",   # agent-tier tasks each get work/<id>/
              "attachments": "~/.night-elves/attachments"},  # a task's files: attachments/<id>/
    "budget": {
        "monthly_credit_usd": 100.0,   # API credit that expires each cycle
        "cycle_day": 1,                # day of month the credit refreshes (1-28)
        "start_fraction": 0.5,         # start spending credit after this share of the cycle
        "endgame_days": 7,             # last N days: frontier model also executes hard tasks
        "burst": 1.5,                  # tonight's allowance = remaining/days_left * burst
        "per_night_cap_usd": 15.0,
        "conserve_night_cap_usd": 2.0, # early-cycle cap, for escalations only
        "max_usd_per_task": 3.0,       # API credit one task may use, all its calls; 0 = no limit
    },
    "limits": {"max_attempts": 3, "escalate_after": 2, "max_minutes": 360, "hard_priority": 3,
               "check_timeout": 600,  # seconds an agent's CHECK command may run
               "max_timeouts": 4,  # agent runs lost to the time limit before the task fails
               "local_on_login_failure": False},  # allow one reviewed local recovery per night
    "roles": {"local": "local", "frontier_api": "claude_api",
              "frontier_sub": "claude_cli", "second_opinion": "codex", "agent": "claude_agent",
              "local_vision": "",  # a local model that sees images, e.g. "local_vision"
              "local_fallback": "",  # ordinary prose when the primary local writer fails
              "local_review": "",  # reviews local answers; "" = the local model itself
              "local_agent": "",  # agent tasks try this first, e.g. "local_agent" (opencode)
              "local_agent_trial": "",  # first attempts only, optional backend.trial_tasks
              "small_agent_trial": "",  # small coding edits with a named test
              "local_research_trial": "",  # only after the local planner decides to search
              "vision_fallback": "",  # second local vision model for a retry
              "precision_vision": "",  # exact fields or structured output from a PDF
              # A manager for the local agent, e.g. "codex" for each: it reads the workspace.
              "agent_plan": "",     # writes the plan the local agent follows
              "agent_review": "",   # reads work whose check passed, before it is accepted
              "agent_handoff": "",  # writes a note for the next run when one stops unfinished
              "stand_in": "",       # reviews or manages when the backend named for it can't
              "classifier": "",  # sizes up auto tasks (agent, web or answer); "" = local, "off"
              "guide": ""},  # writes a task's Guide / fix; "" = frontier_sub, else frontier_api
    "github": {"owner": "", "inventory_command": ""},  # read context only, never grants writes
    "push": {"owners": [], "github_app": False, "prompt_targets": False, "lan_prompt_targets": False},
    "services": {},
    "backends": {},
    "web": {"host": "127.0.0.1", "port": 8377, "token_env": "ELVES_TOKEN", "sms_allow": [],
            "max_upload_mb": 2048,  # one task's files, sent through the web intake
            "public_url": "",  # e.g. the Tailscale address; digests link each result there
            "tailscale_login": "", "tailscale_ips": [],  # optional trusted Serve device
            # Optional LAN listener. Off while view_port is 0.
            "view_host": "0.0.0.0", "view_port": 0, "view_token_env": "ELVES_VIEW_TOKEN",
            "view_lan_subnet": "",  # optional private IPv4 subnet for direct token-free access
            "view_lan_control": False,  # grant full queue access only on that subnet
            "view_tasks": True},  # include individual task pages in read-only mode
    "agent_web": {"enabled": False, "search_url": "http://127.0.0.1:8888"},
    "notify": {"argv": []},
}

# Roles that may name several backends, the preferred first: the first that can run now does
# the job (see policy.names).
ROLE_LISTS = ("frontier_sub", "agent", "second_opinion", "stand_in", "agent_plan",
              "agent_review", "agent_handoff", "guide")

def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out

def find_config(path: str | None = None) -> Path | None:
    for c in [path, os.environ.get("ELVES_CONFIG"), "config.toml", "~/.night-elves/config.toml"]:
        if c and Path(c).expanduser().is_file():
            return Path(c).expanduser()
    return None

def load(path: str | None = None) -> dict:
    p = find_config(path)
    cfg = _merge(DEFAULTS, tomllib.loads(p.read_text()) if p else {})
    from .agentweb import local_search
    if type(cfg["agent_web"]["enabled"]) is not bool:
        raise ValueError("agent_web.enabled must be true or false")
    if cfg["agent_web"]["enabled"]:
        local_search(cfg["agent_web"]["search_url"])
    for key in ("panzer_war", "panzer_repair", "panzer_publish", "night_elves_explore", "night_elves_repair"):
        if type(cfg["jobs"][key]) is not bool:
            raise ValueError(f"jobs.{key} must be true or false")
    if type(cfg["limits"]["local_on_login_failure"]) is not bool:
        raise ValueError("limits.local_on_login_failure must be true or false")
    for name, c in cfg["backends"].items():
        if c.get("type") == "command" and "max_runs_per_night" in c:
            limit = c["max_runs_per_night"]
            if limit != "unlimited" and (type(limit) is not int or limit < 0):
                raise ValueError(f'{name}: max_runs_per_night must be a nonnegative integer or "unlimited"')
        count = c.get("trial_tasks")
        if count is not None and (type(count) is not int or count < 1):
            raise ValueError(f"{name}: trial_tasks must be a positive integer when set")
        if "use_setup_token" in c and (type(c["use_setup_token"]) is not bool or
                c.get("type") != "command" or not c.get("argv") or
                os.path.basename(c["argv"][0]) != "claude"):
            raise ValueError(f"{name}: use_setup_token is a boolean for Claude commands only")
    for k in ("db", "results", "work", "attachments"):
        cfg["paths"][k] = str(Path(cfg["paths"][k]).expanduser())
    for role, v in cfg["roles"].items():
        if not isinstance(v, str) and not (role in ROLE_LISTS and isinstance(v, list)
                                           and all(isinstance(n, str) for n in v)):
            raise ValueError(f"roles.{role} must be a backend's name"
                             + (", or a list of them" if role in ROLE_LISTS else ""))
    for role, expected in (("local_agent_trial", "command"), ("small_agent_trial", "command"),
                           ("local_research_trial", "openai_compat")):
        name = cfg["roles"].get(role)
        if name:
            c = cfg["backends"].get(name, {})
            if c.get("type") != expected:
                raise ValueError(f"{role} requires a {expected} backend")
    agents = [cfg["roles"][r] for r in ("local_agent", "local_agent_trial", "small_agent_trial")
              if cfg["roles"][r]]
    if len(agents) != len(set(agents)):
        raise ValueError("Local agent roles require distinct backends for trial accounting")
    precision = cfg["roles"]["precision_vision"]
    if precision and not cfg["backends"].get(precision, {}).get("vision"):
        raise ValueError("precision_vision requires a vision backend")
    writer = cfg["roles"]["local_fallback"]
    if writer and cfg["backends"].get(writer, {}).get("type") != "openai_compat":
        raise ValueError("local_fallback requires an openai_compat backend")
    owner = cfg["github"]["owner"]
    if not isinstance(owner, str) or (owner and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}", owner)):
        raise ValueError("github.owner must be a GitHub login, without @ or a repository name")
    if not isinstance(cfg["github"]["inventory_command"], str):
        raise ValueError("github.inventory_command must be a string")
    if not isinstance(cfg["push"]["github_app"], bool):
        raise ValueError("push.github_app must be true or false")
    if cfg["push"]["github_app"]:
        from . import github_app
        github_app.manifest(cfg)  # validate the allowed account and HTTPS callback
    for name in ("prompt_targets", "lan_prompt_targets"):
        if type(cfg["push"][name]) is not bool:
            raise ValueError(f"push.{name} must be true or false")
    if cfg["push"]["lan_prompt_targets"] and not cfg["push"]["prompt_targets"]:
        raise ValueError("LAN prompt publishing requires push.prompt_targets")
    if cfg["push"]["prompt_targets"] and not cfg["push"]["github_app"]:
        raise ValueError("Prompt publishing requires the GitHub App")
    if cfg["jobs"]["night_elves_repair"] and not (cfg["jobs"]["night_elves_explore"]
            and cfg["jobs"]["night_elves_soak"] and owner.lower() == "jsherman999"):
        raise ValueError("Night Elves automatic repair requires the Studio's browser soak and exploration.")
    if cfg["jobs"]["night_elves_soak"]:
        from . import site_soak
        site_soak.validate(cfg)
    if cfg["services"]:
        from . import studio
        studio.validate(cfg)
    web = cfg["web"]
    login, ips = web["tailscale_login"], web["tailscale_ips"]
    if login or ips:
        site = urlsplit(web["public_url"])
        if (web["host"] != "127.0.0.1" or site.scheme != "https" or not site.hostname
                or not site.hostname.endswith(".ts.net") or site.username is not None
                or site.password is not None or site.path not in ("", "/") or site.query or site.fragment):
            raise ValueError("Tailscale sign-in requires loopback and an HTTPS .ts.net public_url")
        if not isinstance(login, str) or not login.strip() or not isinstance(ips, list) or not ips:
            raise ValueError("Set both web.tailscale_login and web.tailscale_ips")
        ranges = [ipaddress.ip_network(net) for net in ("100.64.0.0/10", "fd7a:115c:a1e0::/48")]
        for ip in ips:
            if not isinstance(ip, str) or not any(ipaddress.ip_address(ip) in net for net in ranges):
                raise ValueError("web.tailscale_ips must contain individual Tailscale addresses")
    day = cfg["budget"]["cycle_day"]
    if not 1 <= day <= 28:
        raise ValueError("budget.cycle_day must be between 1 and 28")
    return cfg
