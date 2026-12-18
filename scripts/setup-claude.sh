#!/bin/sh
# Complete browser approval on this computer and install on an SSH worker.
set -eu
if [ "$#" -ne 1 ] || [ -z "$1" ] || [ ! -t 0 ] || [ ! -t 1 ]; then
    echo 'Run in a private terminal: scripts/setup-claude.sh user@worker' >&2
    exit 2
fi
host=$1
ssh -o BatchMode=yes -- "$host" 'test -x "$HOME/.local/bin/elf" && "$HOME/.local/bin/elf" auth --help >/dev/null' || {
    echo "Check SSH and the worker's elf installation." >&2
    exit 1
}
echo 'Approve Claude in your browser. Copy the resulting token for the hidden prompt.'
echo 'Keep this terminal private. The Studio verifies the token with one tool-free request.'
claude setup-token
exec ssh -t -o BatchMode=yes -- "$host" 'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; exec "$HOME/.local/bin/elf" auth --install-claude'
