#!/usr/bin/env python3
"""List public repositories for the configured GitHub owner. No credentials or Git settings required."""
import argparse
import gzip
import http.client
import json
import re
import sys
import time
import urllib.request
from pathlib import Path


def fetch(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "Accept-Encoding": "gzip",
                                               "User-Agent": "local-agent-public-repos"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                data = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return json.loads(data)
        except (http.client.IncompleteRead, ConnectionResetError, TimeoutError, EOFError):
            if attempt == 2:
                raise
            time.sleep(attempt + 1)


def repositories(owner):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner):
        raise ValueError("Expected a GitHub login")
    owner = owner.lower()
    rows = {}
    page = 1
    while True:
        url = f"https://api.github.com/users/{owner}/repos?type=owner&sort=full_name&per_page=100&page={page}"
        batch = fetch(url)
        if not isinstance(batch, list):
            raise ValueError("Invalid repository listing")
        for repo in batch:
            name = repo["full_name"]
            if (repo["owner"]["login"].lower() != owner or name.split("/")[0].lower() != owner
                    or repo["private"] is not False or repo.get("visibility") != "public"):
                raise ValueError("Unexpected owner or visibility in public listing")
            if name in rows:
                raise ValueError("Repository list changed during pagination. Retry the listing.")
            rows[name] = {k: repo[k] for k in ("full_name", "html_url", "default_branch",
                                               "has_pages", "archived", "fork")}
        if len(batch) < 100:
            return list(rows.values())
        page += 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("login", nargs="?", help="GitHub login (defaults to the skill's owner.txt)")
    args = parser.parse_args()
    try:
        owner = args.login or (Path(__file__).resolve().parents[1] / "owner.txt").read_text().strip()
        print(json.dumps(repositories(owner), indent=2))
    except (OSError, http.client.HTTPException, EOFError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"Public GitHub inventory unavailable: {error}")
