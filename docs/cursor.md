# Cursor Agent → Langfuse tracing

> Langfuse now has [its own Cursor plugin](https://github.com/langfuse/cursor-observability-plugin), which also records
> tokens, cost and tool outputs. Use this hook only if you want a small script you can read in full.

The same "instrument the trail, not the agent" approach as the Claude Code hook,
adapted to **Cursor**. A `stop` hook fires at the end of every Cursor agent turn,
reads the new lines of Cursor's conversation transcript, and replays them into
Langfuse as session-grouped traces: one trace per turn, a generation per assistant
message, and nested tool-call spans.

Like the Claude Code path, it is **zero code intrusion** (reads transcripts after
the fact), **fail-open** (every path exits 0; flush capped at 5 s on a daemon
thread), **opt-in per project**, and keeps the secret in the macOS Keychain.

> **Honest scope:** Cursor's transcript records **less** than Claude Code's. See
> [What you get vs. Claude Code](#what-you-get-vs-claude-code). You still get the
> full prompt → response → tool-call structure; you do **not** get token/cost,
> real per-event timings, or tool outputs, because Cursor doesn't write them.

---

## How it works

```
┌────────────────┐   writes     ┌──────────────────────────────────────────────┐
│  Cursor agent  │ ───────────▶ │ ~/.cursor/projects/<enc-cwd>/agent-transcripts │
│  (CLI or IDE)  │              │        /<id>/<id>.jsonl                         │
└──────┬─────────┘              └───────────────────┬────────────────────────────┘
       │ fires `stop` hook (end of each turn)        │ reads new bytes
       │ stdin: conversation_id, transcript_path,    ▼
       │        model, workspace_roots      ┌──────────────────────────┐
       └──────────────────────────────────▶│ cursor_langfuse_hook.py   │
                                            │ parse → turns → spans     │
                                            └───────────┬──────────────┘
                                                        │ batched, async, 5s cap
                                                        ▼
                                            ┌──────────────────────────┐
                                            │         Langfuse          │
                                            └──────────────────────────┘
```

The `stop` hook works in the **Cursor CLI (`cursor-agent`) and the IDE**. (Cursor's
still-incomplete CLI hooks are `afterAgentResponse`/`afterAgentThought` — this
design does **not** use those; it uses `stop` + the on-disk transcript.) The
`stop` payload conveniently carries `model`/`model_id`, which the transcript
itself omits.

---

## What you get vs. Claude Code

Cursor's transcript JSONL is much sparser than Claude Code's. Verified against
real transcripts, each row is just `{"role", "message":{"content":[…]}}` with
`text` and `tool_use` blocks, plus a `turn_ended` control row. That drives the
differences below.

| Signal | Claude Code hook | Cursor hook | Why |
|---|---|---|---|
| User prompt / assistant text | ✅ | ✅ | present in transcript |
| Tool calls (name + input) | ✅ | ✅ | present as `tool_use` blocks |
| Nested generation → tool spans | ✅ | ✅ | reconstructed the same way |
| Session grouping (per conversation) | ✅ | ✅ | `conversation_id` → `session_id` |
| Model on each generation | ✅ | ✅ | from the `stop` payload |
| **Tool outputs / results** | ✅ | ❌ | Cursor omits `tool_result` from the transcript |
| **Token usage / cost** | ✅ | ❌ | Cursor omits `usage` from the transcript |
| **Real per-event timestamps** | ✅ (backdated) | ❌ (synthetic order) | Cursor omits timestamps |

Cursor spans are tagged `cursor` (Claude Code's are `claude-code`) and named
`Cursor Agent - Turn N`. Metadata on each turn flags `timings: synthetic` and
`token_usage: unavailable` so the limitation is visible in Langfuse itself.

---

## Tracking which model was used

The transcript doesn't record the model, but the `stop` payload does — and since
`stop` fires **once per turn**, the model is captured per turn. That means model
**switches within a single conversation** are tracked, not just the first one.

Each turn's trace gets model info in three places, so you can slice however you like:

- **Filterable tags** on the trace:
  - `model:<slug>` — e.g. `model:claude-opus-4-7-thinking-max` (the descriptive
    slug, including thinking/effort/max where present).
  - `model_id:<id>` — e.g. `model_id:claude-opus-4-7` (the structured id, added
    only when it differs from the slug).
  In Langfuse's **Traces**/**Sessions** views, filter by these tags to see every
  turn run on a given model, or to spot where a session switched models.
- **`model` on each generation** — so Langfuse's per-model rollups and the
  generation detail view show it directly.
- **Turn metadata** — `model`, `model_id`, `model_slug`, and `model_params`
  (the selected thinking / effort / context knobs, flattened from the payload's
  `model_params`).

If the payload omits a model (rare), the trace falls back to `model:cursor-agent`.

> **Caveat:** if several turns are flushed and processed in a single `stop`
> invocation (e.g. the transcript lagged), they're all attributed to the *current*
> turn's model, since past turns' models aren't in the transcript. In normal
> per-turn operation this is exact.

---

## Quickstart

**Prerequisites:** macOS (Keychain wrapper), Python 3.9+, a Langfuse project.

```bash
# 1. From the cloned repo, install the Cursor stop hook. This copies the hook +
#    wrapper into ~/.cursor/hooks/, builds an isolated venv with a pinned
#    Langfuse SDK (>=4.0,<5), and merges a `stop` entry into ~/.cursor/hooks.json.
./scripts/install_cursor.sh

# 2. Store your Langfuse SECRET key in the Keychain (hidden prompt; never echoed,
#    never in shell history, never in this repo).
security add-generic-password -U -a "$USER" -s LANGFUSE_SECRET_KEY -T /usr/bin/security -w

# 3. Opt a project in: copy the example into that project's .cursor/ and fill in
#    your PUBLIC key + base URL. (Drop it at ~/.cursor/langfuse.env to enable
#    tracing for every project instead.)
cp examples/cursor-langfuse.env.example <your-project>/.cursor/langfuse.env

# 4. Restart Cursor (or start a fresh `cursor-agent` run) so it reloads hooks.json.
```

Run a Cursor agent turn in that project, let it finish, then check:

```bash
cat ~/.cursor/state/langfuse_hook.log     # expect:  Processed N turns in ...
```

…and your Langfuse project's **Tracing** tab for traces named
**`Cursor Agent - Turn N`** tagged `cursor`.

---

## The secure / opt-in model

Cursor does **not** inject an `env` block into hooks the way Claude Code's
`settings.local.json` does. So config lives in a small file the hook reads, and
the secret still never touches disk:

| Lives in | What | Committed to git? |
|---|---|---|
| **macOS Keychain** | `LANGFUSE_SECRET_KEY` (the secret) | never |
| `<project>/.cursor/langfuse.env` | `TRACE_TO_LANGFUSE=true`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_BASE_URL` | gitignored |
| `~/.cursor/langfuse.env` (optional) | same, applied globally as a default | your choice |
| `~/.cursor/hooks.json` | the `stop` hook registration only | n/a (personal global) |

**Config precedence** (most specific wins): process env → project
`.cursor/langfuse.env` → global `~/.cursor/langfuse.env`. If `TRACE_TO_LANGFUSE`
is not exactly `true`, the hook is a true no-op and **never touches the Keychain**.

Two ways to scope which projects trace:

1. **Global hook + per-project opt-in** (recommended, mirrors the Claude setup):
   register the hook once in `~/.cursor/hooks.json` (what `install_cursor.sh`
   does), and drop `.cursor/langfuse.env` only in the projects you want.
2. **Per-project hook**: skip the global registration and instead put the `stop`
   entry in a project's own `.cursor/hooks.json` (path relative to project root).

---

## Configuration reference

Set these in `.cursor/langfuse.env` (or export them):

| Key | Required | Default | Meaning |
|---|---|---|---|
| `TRACE_TO_LANGFUSE` | yes | — | Must be `true` to enable. Hard gate. |
| `LANGFUSE_PUBLIC_KEY` | yes | — | `pk-lf-…` public key. |
| `LANGFUSE_BASE_URL` | no | `https://cloud.langfuse.com` | EU/US cloud or self-hosted URL. |
| `LANGFUSE_SECRET_KEY` | no | (Keychain) | If set, used instead of the Keychain. |
| `CURSOR_LANGFUSE_KEYCHAIN_ITEM` | no | `LANGFUSE_SECRET_KEY` | Keychain item name for the secret. |
| `CURSOR_LANGFUSE_DEBUG` | no | `false` | Verbose logs to `~/.cursor/state/langfuse_hook.log`. |
| `CURSOR_LANGFUSE_MAX_CHARS` | no | `20000` | Cap per-field text length. |
| `CURSOR_LANGFUSE_FLUSH_WAIT_S` | no | `1.5` | Seconds to wait for Cursor to flush the transcript before reading. |

---

## Files this installs

| Path | Purpose |
|---|---|
| `~/.cursor/hooks/cursor_langfuse_hook.py` | the hook (Cursor-schema parser + emitter) |
| `~/.cursor/hooks/cursor_langfuse_hook_wrapper.sh` | thin venv launcher |
| `~/.cursor/hooks/.venv/` | isolated venv, pinned `langfuse>=4.0,<5` |
| `~/.cursor/hooks.json` | `stop` hook registration (merged, non-clobbering) |
| `~/.cursor/state/langfuse_hook.log` | runtime log |
| `~/.cursor/state/langfuse_state.json` | per-conversation byte offset + turn count |

State is **separate** from the Claude Code hook (`~/.claude/state/…`), so the two
integrations never interfere and can run side by side.

---

## Troubleshooting

- **No log file appears.** The hook only runs on `stop`. Confirm `~/.cursor/hooks.json`
  has your `stop` entry and that you **restarted Cursor** (or started a new
  `cursor-agent`) so it reloaded hooks. In the IDE, check the hooks status/output.
- **`Processed 0 turns`.** The transcript may not have flushed yet at `stop` time;
  the next turn's `stop` picks up the remainder (byte offset is persisted). If it
  never advances, set `CURSOR_LANGFUSE_DEBUG=true` and inspect the log.
- **`no Langfuse secret found`.** Store it in the Keychain (step 2) or set
  `LANGFUSE_SECRET_KEY` in the env file. Check the item name matches
  `CURSOR_LANGFUSE_KEYCHAIN_ITEM`.
- **`transcript_path` is null.** Transcripts are disabled in Cursor; the hook
  falls back to reconstructing the path from `workspace_roots` + `conversation_id`,
  but enabling transcripts is more reliable.
- **Traces show `model: cursor-agent`.** The `stop` payload didn't include a
  model slug; the hook fell back to a placeholder.
- **Cloud agents.** Lifecycle-hook coverage for Cursor Cloud agents has lagged the
  local CLI/IDE; if `stop` doesn't fire in a cloud run, no trace is emitted there.
  Local CLI and IDE are the supported paths.
- **No token/cost or tool outputs in Langfuse.** Expected — Cursor doesn't record
  them (see the table above). This is a Cursor transcript limitation, not a bug.

---

## Uninstall

```bash
# Remove the `stop` entry from ~/.cursor/hooks.json (edit by hand or restore the
# .json.bak the installer wrote), then optionally:
rm -rf ~/.cursor/hooks/cursor_langfuse_hook.py \
       ~/.cursor/hooks/cursor_langfuse_hook_wrapper.sh
# Per-project opt-in is off the moment you delete .cursor/langfuse.env.
```
