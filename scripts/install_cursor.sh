#!/usr/bin/env bash
#
# install_cursor.sh — set up the Cursor Agent -> Langfuse `stop` hook.
#
# What it does (all idempotent):
#   1. Copies hooks/cursor_langfuse_hook.py + cursor_langfuse_hook_wrapper.sh
#      into ~/.cursor/hooks/
#   2. Builds an isolated venv at ~/.cursor/hooks/.venv with a PINNED Langfuse SDK
#      (>=4.0,<5 — the hook depends on SDK-4.x internals; v5 would emit zero traces).
#   3. Merges a `stop`-hook entry into ~/.cursor/hooks.json WITHOUT clobbering any
#      existing hooks (the command is the wrapper's ABSOLUTE path).
#
# It does NOT touch your secret (Keychain) and does NOT opt any project in
# (that's the per-project .cursor/langfuse.env — see examples/).
#
# Re-running is safe: copies overwrite, the venv is reused, and the hooks.json
# entry is only added if missing.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_HOOK="$REPO_DIR/hooks/cursor_langfuse_hook.py"
SRC_WRAPPER="$REPO_DIR/hooks/cursor_langfuse_hook_wrapper.sh"

CURSOR_DIR="$HOME/.cursor"
HOOK_DIR="$CURSOR_DIR/hooks"
STATE_DIR="$CURSOR_DIR/state"
VENV_DIR="$HOOK_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
HOOKS_JSON="$CURSOR_DIR/hooks.json"
WRAPPER_DEST="$HOOK_DIR/cursor_langfuse_hook_wrapper.sh"

LANGFUSE_SPEC="langfuse>=4.0,<5"

say()  { printf '  %s\n' "$*"; }
ok()   { printf '\342\234\223 %s\n' "$*"; }
warn() { printf '\342\232\240 %s\n' "$*" >&2; }
die()  { printf '\342\234\227 %s\n' "$*" >&2; exit 1; }

# --- preflight ---
[ -f "$SRC_HOOK" ]    || die "missing $SRC_HOOK — run this from the cloned repo."
[ -f "$SRC_WRAPPER" ] || die "missing $SRC_WRAPPER — run this from the cloned repo."
command -v python3 >/dev/null 2>&1 || die "python3 not found on PATH (need 3.9+)."

PYVER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
say "python3 = $PYVER"

# --- 1. copy hook + wrapper ---
mkdir -p "$HOOK_DIR" "$STATE_DIR"
cp "$SRC_HOOK"    "$HOOK_DIR/cursor_langfuse_hook.py"
cp "$SRC_WRAPPER" "$WRAPPER_DEST"
chmod +x "$WRAPPER_DEST"
ok "installed hook + wrapper into $HOOK_DIR"

# --- 2. venv with pinned SDK ---
if [ ! -x "$VENV_PY" ]; then
    say "creating venv at $VENV_DIR"
    python3 -m venv "$VENV_DIR"
fi
"$VENV_PY" -m pip install --quiet --upgrade pip >/dev/null
say "installing $LANGFUSE_SPEC (this is the pin that matters)"
"$VENV_PY" -m pip install --quiet "$LANGFUSE_SPEC"
INSTALLED_VER="$("$VENV_PY" -c 'import langfuse; print(getattr(langfuse, "__version__", "?"))' 2>/dev/null || echo "?")"
ok "langfuse $INSTALLED_VER in venv"

# --- 3. merge `stop` hook into ~/.cursor/hooks.json (non-clobbering) ---
HOOK_CMD="$WRAPPER_DEST"
HOOKS_JSON="$HOOKS_JSON" HOOK_CMD="$HOOK_CMD" "$VENV_PY" - <<'PY'
import json, os, sys
from pathlib import Path

hooks_path = Path(os.environ["HOOKS_JSON"])
hook_cmd = os.environ["HOOK_CMD"]

data = {}
if hooks_path.exists():
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            print("\u26a0 hooks.json is not a JSON object; leaving it untouched.", file=sys.stderr)
            sys.exit(0)
    except Exception as e:
        print(f"\u2717 hooks.json exists but is invalid JSON ({e}); refusing to overwrite.", file=sys.stderr)
        sys.exit(1)

data.setdefault("version", 1)
hooks = data.setdefault("hooks", {})
if not isinstance(hooks, dict):
    print("\u2717 hooks.json 'hooks' is not an object; refusing to modify.", file=sys.stderr)
    sys.exit(1)
stop = hooks.setdefault("stop", [])
if not isinstance(stop, list):
    print("\u2717 hooks.json 'hooks.stop' is not an array; refusing to modify.", file=sys.stderr)
    sys.exit(1)

def already_registered(stop_list) -> bool:
    for entry in stop_list:
        if isinstance(entry, dict) and entry.get("command") == hook_cmd:
            return True
        # tolerate Claude-Code-style nested shape too
        if isinstance(entry, dict):
            for h in entry.get("hooks", []) or []:
                if isinstance(h, dict) and h.get("command") == hook_cmd:
                    return True
    return False

if already_registered(stop):
    print("\u2713 stop hook already registered in hooks.json (no change)")
    sys.exit(0)

stop.append({"command": hook_cmd})

if hooks_path.exists():
    bak = hooks_path.with_suffix(".json.bak")
    bak.write_text(hooks_path.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"  backed up existing hooks.json -> {bak.name}")

hooks_path.parent.mkdir(parents=True, exist_ok=True)
tmp = hooks_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, hooks_path)
print("\u2713 registered stop hook in hooks.json")
PY

cat <<EOF

Next steps:
  1. Store your Langfuse SECRET key in the Keychain (prompts on a hidden line):
       security add-generic-password -U -a "\$USER" -s LANGFUSE_SECRET_KEY -T /usr/bin/security -w

  2. Opt a project in: copy examples/cursor-langfuse.env.example to that project's
     .cursor/langfuse.env and fill in your PUBLIC key + LANGFUSE_BASE_URL.
     (Or drop it at ~/.cursor/langfuse.env to enable everywhere.)

  3. Run a Cursor agent session there, let a turn finish, then check:
       cat ~/.cursor/state/langfuse_hook.log     # expect: Processed N turns in ...

  Note: restart Cursor (or start a new cursor-agent run) so it reloads hooks.json.
EOF
