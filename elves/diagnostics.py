"""Classify evidence from the agent, its tools and the independent check separately."""
from __future__ import annotations
import re
from urllib.parse import urlsplit

DENIED = re.compile(
    r"(?im)^(?:curl: \(56\) |[^:\n]{1,50}: )?(?:CONNECT tunnel failed, response 403|"
    r"Tunnel connection failed: 403|X-Proxy-Error: blocked-by-allowlist|"
    r"HTTP/1\.[01] 403 host is not on the allow list)")
MARKER = re.compile(r"(?im)^BLOCKED:[ \t]*NETWORK\b[ \t]*([a-z0-9.-]*)")
PROXY = re.compile(r"(?i)blocked-by-allowlist|host is not on the allow list|"
                   r"403 CONNECT tunnel failed|CONNECT tunnel failed, response 403")
HOST = re.compile(r"[a-z0-9.-]{1,253}", re.I)


def hostname(value):
    try:
        name = urlsplit(value).hostname if "://" in value else value
    except ValueError:
        return ""
    return name if name and HOST.fullmatch(name) else ""


class NetworkWatch:
    """Only inspect actual command results. Don't count copied page text or model narration."""
    def __init__(self):
        self.count = 0
        self.hosts = []
        self.stop = False

    def observe(self, tool, state):
        if tool not in ("bash", "shell") or state.get("status") not in ("completed", "error"):
            return
        command = (state.get("input") or {}).get("command") or ""
        if not isinstance(command, str) or not re.search(r"\b(?:curl|wget|python3?|node)\b", command):
            return
        output = str(state.get("output") or state.get("error") or "")
        if DENIED.search(output) and "$ELVES_WEB" not in command:
            self.count += 1
            match = re.search(r"https?://[^\s'\"<>]+", command)
            host = hostname(match[0]) if match else ""
            if host and host not in self.hosts:
                self.hosts.append(host)
            if self.count >= 3:
                self.stop = True
        elif "$ELVES_WEB" in command and "Untrusted public data." in output:
            self.count = 0
            self.hosts.clear()
        elif re.search(r"(?im)^HTTP/[\d.]+ 2\d\d\b", output):
            self.count = 0
            self.hosts.clear()

    def reason(self):
        hosts = ", ".join(self.hosts[:3]) or "the requested website"
        return ("Network blocked. The sandbox refused three connection attempts to "
                f"{hosts}. The workspace is saved. Check public research access or provide "
                "the missing sources before retrying.")


def blocked_reason(answer):
    end = answer[-2000:]
    marker = MARKER.search(end)
    if marker or PROXY.search(end):
        host = hostname(marker[1]) if marker else ""
        where = f" to {host}" if host else ""
        why = "The sandbox refused the connection" if PROXY.search(end) else "The agent reported required access was unavailable"
        return (f"Network blocked. {why}{where}. Work is incomplete. "
                "Check public research access or provide the missing sources before retrying.")
    return ""


def incomplete(answer):
    lines = [s.strip() for s in answer.splitlines() if s.strip() and
             not s.lstrip().startswith(("STATUS:", "CHECK:", "PUSH:", "```"))]
    reason = next((line for line in reversed(lines) if re.search(
        r"(?i)blocked|remaining|unable|could not|missing|unfinished|limitation|failed", line)), "")
    return "Work incomplete. " + (reason[:320] or "The agent reported STATUS: INCOMPLETE.")


def display(error):
    """Return a short label and explanation, including for saved pre-upgrade rows."""
    if error.startswith("Network blocked."):
        return "Network blocked", error.removeprefix("Network blocked.").strip()
    if "STATUS: INCOMPLETE" in error and (msg := blocked_reason(error)):
        return display(msg)
    clean = error.removeprefix("not accepted: ")
    if clean.startswith("Work incomplete.") or "STATUS: INCOMPLETE" in clean:
        return "Work incomplete", clean.removeprefix("Work incomplete.").strip()[:350]
    if any(x in error.lower() for x in ("login required", "claude auth login", "elf auth",
                                        "authentication_failed", "login expired", "failed to authenticate")):
        return "Authentication required", error
    if error.startswith("not accepted: You reported STATUS: DONE, but your check"):
        return "Verification failed", error.removeprefix("not accepted: ").split(" Fix the work")[0]
    if "timed out after" in error or "stalled for" in error:
        return "Time limit reached", error
    return "Last error", error
