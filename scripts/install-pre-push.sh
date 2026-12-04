#!/bin/sh
set -eu
cd "$(git rev-parse --show-toplevel)"
if git config --get core.hooksPath >/dev/null; then
    echo "Integrate the security gate with the configured hooks directory." >&2
    exit 1
fi
hook="$(git rev-parse --git-path hooks)/pre-push"
mkdir -p "$(dirname "$hook")"
if [ -e "$hook" ] || [ -L "$hook" ]; then
    if [ -f "$hook" ] && [ ! -L "$hook" ] && cmp -s scripts/pre-push "$hook"; then
        chmod +x "$hook"
        exit 0
    fi
    echo "Integrate the security gate with the existing pre-push hook." >&2
    exit 1
fi
( set -C; cat scripts/pre-push > "$hook" )
chmod +x "$hook"
