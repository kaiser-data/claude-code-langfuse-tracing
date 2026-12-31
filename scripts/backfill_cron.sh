#!/usr/bin/env bash
# Langfuse backfill wrapper — run manually whenever you want a batch processed.
#
# Mirrors hooks/langfuse_hook_wrapper.sh: pulls the secret from the macOS
# Keychain, reads the public key from ~/.claude/settings.json if not already
# in the environment, then runs backfill.py in the repo's .venv, or in the live
# hook's venv if there is none.
#
# Manual usage (one budget-limited batch, ~1,000 events, safe to re-run):
#   ./scripts/backfill_cron.sh
#
# Optional crontab example if you ever want it scheduled (09:30 daily):
#   30 9 * * * /path/to/claude-code-langfuse-tracing/scripts/backfill_cron.sh >> ~/.claude/state/langfuse_backfill.log 2>&1

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$SCRIPT_DIR/../.venv/bin/python"
[ -x "$VENV_PY" ] || VENV_PY="$HOME/.claude/hooks/.venv/bin/python"
BACKFILL="$SCRIPT_DIR/backfill.py"

if [ -z "${LANGFUSE_SECRET_KEY:-}" ]; then
    secret="$(security find-generic-password -a "$USER" -s LANGFUSE_SECRET_KEY -w 2>/dev/null || true)"
    if [ -n "$secret" ]; then
        export LANGFUSE_SECRET_KEY="$secret"
    fi
fi

if [ -z "${LANGFUSE_PUBLIC_KEY:-}" ] && [ -f "$HOME/.claude/settings.json" ]; then
    pk="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("env",{}).get("LANGFUSE_PUBLIC_KEY",""))' "$HOME/.claude/settings.json" 2>/dev/null || true)"
    if [ -n "$pk" ]; then
        export LANGFUSE_PUBLIC_KEY="$pk"
    fi
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] backfill run starting"

if [ -x "$VENV_PY" ]; then
    exec "$VENV_PY" "$BACKFILL" "$@"
else
    exec python3 "$BACKFILL" "$@"
fi
