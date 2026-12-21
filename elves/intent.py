"""Interpret the submitter's own instructions, independently of repository lookup."""
import re

# Split sentences, not dots in hostnames. Instructions inside examples or code are data.
_IGNORED = re.compile(r'(?ms)^\s*>[^\n]*|' + r'```.*?(?:```|\Z)|' + r'`[^`\n]*`|“[^”]*”|"[^"]*"|(?<!\w)\'[^\'\n]*\'(?!\w)')
_COMMAND = re.compile(
    r"(?i)(?:^|[,;:]\s*|\b(?:and|then|please|also|finally|can you|could you|would you|go ahead and)\s+)"
    r"(?:please\s+)?(?:git\s+)?push\b(?!\s+(?:notifications?|alerts?|buttons?|back)\b)")
_LOCAL = re.compile(r"(?i)\b(?:(?:do\s+not|don['’]t|never|avoid|without|no)\s+(?:git\s+)?push(?:ing|es)?\b|"
                    r"keep (?:it |(?:the )?changes )?local\b|local[- ]only\b|read[- ]only task\b|dry[- ]run\b)")
_PATH = re.compile(r"(?i)(?<![\w./@-])(?P<url>(?:https?://)?github\.com/|git@github\.com:)?"
                   r"(?P<owner>[a-z0-9-]+)/(?P<name>[a-z0-9_][a-z0-9._-]*)"
                   r"(?:@(?P<branch>[a-z0-9_][a-z0-9._/-]*))?")
_BRANCH = re.compile(r"(?i)\b(?:to|on|into)\s+(?:the\s+)?(?:branch\s+)?(main|master|develop|trunk)(?![\w./-])")
_UNCERTAIN = re.compile(r"(?i)\b(?:unless|instead|except|example|quote|simulate|pretend|fork|pull request)\b|\bif\b(?!\s+(?:the |all )?(?:tests?|checks?|review)\s+(?:pass(?:es)?|succeed(?:s)?|are green)\b)")


def visible(text):
    def strip_example(match):
        # Keep a literal destination in Markdown, never an example command.
        value = match[0]
        if value.startswith("`") and _PATH.fullmatch(value[1:-1]):
            return value[1:-1]
        return " "
    return _IGNORED.sub(strip_example, text)


def local(text):
    return bool(_LOCAL.search(visible(text)))


def resolve(owner, text):
    """Return (push requested, destination or None). Never guess between repositories."""
    text = visible(text)
    clauses = re.split(r"(?<=[.!?;])\s+|\n+", text)
    actions = [c for c in clauses if _COMMAND.search(c.strip()) and
               not re.match(r"(?i)^\s*(?:example|quote|how (?:to|do|can)|explain)\b", c)]
    if _LOCAL.search(text):
        return False, None
    if not actions:
        # A request to exercise publication needs a deliberate test destination.
        test = re.search(r"(?i)\b(?:exercise|test|verify)\b[^.!?\n]{0,180}\b(?:github |explicit )?push(?:es)?\s+to\b", text)
        return bool(test), None
    if len(actions) != 1 or _UNCERTAIN.search(actions[0]):
        return True, None
    action = actions[0].strip()
    tail = action[_COMMAND.search(action).end():].strip()
    repos, branches = {}, set()
    for m in _PATH.finditer(text):
        if m["owner"].lower() != owner.lower():
            if m["url"] or (m[0] in tail and re.search(r"(?i)\b(?:to|into|on)\s+" + re.escape(m[0]), tail)):
                return True, None
            continue
        if re.match(r"(?:/(?!\s|$)|@|\?(?!\s|$)|#)", text[m.end():]):
            return True, None
        name = m["name"].rstrip(".").removesuffix(".git")
        repos[name.lower()] = name
        if m["branch"]:
            branches.add(m["branch"].rstrip("."))
    if not repos:
        # Resolve an owned repository by name only when the push explicitly names it.
        bare = re.search(r"(?i)\bto\s+(?:my\s+|the\s+)?(?:repo(?:sitory)?\s+)?"
                         r"([a-z0-9_][a-z0-9._-]*)(?=$|[\s,?!;])", tail)
        if bare:
            name = bare[1].rstrip(".").removesuffix(".git")
            if name.lower() not in {"main", "master", "trunk", "develop", "origin", "git", "github", "it",
                                    "branch", "my", "the", "this", "repo", "repository", "remote", "production"}:
                repos[name.lower()] = name
    if len(repos) != 1:
        return True, None
    name = next(iter(repos.values()))
    branches.update(_BRANCH.findall(tail.rstrip(".")))
    if len(branches) > 1 or (re.search(r"(?i)\bbranch\b", tail) and not branches):
        return True, None
    # Don't silently publish to the default branch when another ref was specified.
    to = re.search(r"(?i)\b(?:to|into)\s+(?:the\s+|my\s+)?(?:repo(?:sitory)?\s+)?([^\s,;!?]+)", tail)
    if to:
        word = to[1].rstrip(".").lower()
        if not (any(m[0].lower().rstrip(".") == word.rstrip("/") for m in _PATH.finditer(text)
                    if m["owner"].lower() == owner.lower()) or word in
                {"github", "origin", "it", "repo", "repository", "branch", name.lower(),
                 *(x.lower() for x in branches)}):
            return True, None
    return True, (name, next(iter(branches), None))
