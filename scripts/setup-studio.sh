#!/bin/bash
# Install into this user's account. Never replace a queue, credentials or edited settings.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
for arg in "$@"; do
  case "$arg" in
    --launchd|--smoke|--agent-web) ;;
    *) echo 'Usage: scripts/setup-studio.sh [--smoke] [--launchd] [--agent-web]' >&2; exit 2 ;;
  esac
done
command -v uv >/dev/null && opencode --version | grep -q 'v2\.' || {
  echo 'Install the Mac Studio local agents and OpenCode v2 first (see README).' >&2
  exit 1
}
command -v srt >/dev/null || npm install -g @anthropic-ai/sandbox-runtime@0.0.82
uv tool install --python 3.12 --editable .
"$(uv tool dir)/night-elves/bin/python" -u scripts/studio.py "$@"
