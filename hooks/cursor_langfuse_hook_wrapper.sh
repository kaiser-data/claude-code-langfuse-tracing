#!/usr/bin/env bash
# Cursor Agent -> Langfuse hook wrapper.
#
# Cursor's `stop` hook runs this command with the JSON payload on stdin. Unlike
# Claude Code, Cursor does NOT inject an `env` block into hooks, so opt-in and
# public config are read by the Python hook from `.cursor/langfuse.env` (project
# or global), and the SECRET is pulled from the macOS Keychain at runtime —
# only when a project/global config set TRACE_TO_LANGFUSE=true.
#
# This wrapper's only job is to resolve the isolated venv and exec the hook,
# passing stdin straight through. Fail-open by design: nothing here may break or
# stall a Cursor session.

set -u

HOOK_DIR="$HOME/.cursor/hooks"
VENV_PY="$HOOK_DIR/.venv/bin/python"
HOOK="$HOOK_DIR/cursor_langfuse_hook.py"

if [ -x "$VENV_PY" ]; then
    exec "$VENV_PY" "$HOOK"
else
    exec python3 "$HOOK"
fi
