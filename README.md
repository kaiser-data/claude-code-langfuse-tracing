<div align="center">

# 🔭 claude-code-langfuse-tracing

### Load your old Claude Code sessions into Langfuse.

**You set up tracing today, so Langfuse starts empty. Your last 30 days are still on your disk.**
**This script turns those session logs into traces, with prompts, tool calls, subagents and tokens at their real times.**

![Platform](https://img.shields.io/badge/platform-macOS-000000?logo=apple&logoColor=white)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Langfuse](https://img.shields.io/badge/Langfuse-SDK%204.x-1e1e2e)
![Tests](https://img.shields.io/badge/tests-18%20passing-22c55e)
![License](https://img.shields.io/badge/license-MIT-22c55e)

</div>

> **Tracing new sessions?** Use [Langfuse's own plugin](https://github.com/langfuse/claude-observability-plugin).
> It does that job better than the hook in this repo. This repo is for the sessions you had before.

## Try it

```bash
git clone https://github.com/kaiser-data/claude-code-langfuse-tracing.git
cd claude-code-langfuse-tracing
python3 -m venv .venv && .venv/bin/pip install "langfuse>=4.7,<5"   # Python 3.10 or newer

# Secret key into the macOS Keychain (asks on a hidden line)
security add-generic-password -U -a "$USER" -s LANGFUSE_SECRET_KEY -T /usr/bin/security -w

export LANGFUSE_PUBLIC_KEY=pk-lf-...
export LANGFUSE_BASE_URL=https://cloud.langfuse.com   # US: https://us.cloud.langfuse.com

./scripts/backfill_cron.sh --dry-run --project my-app   # counts, sends nothing
./scripts/backfill_cron.sh --project my-app             # sends up to 1,000 events
```

Run the last line again until it reports nothing new. Progress is saved, so you can stop at any time.

> **Before you send anything:** the traces contain your prompts, the commands Claude ran and the files it read.
> Nothing is redacted. Without `--project`, **all** projects on this machine are loaded.

## What you get

One trace per prompt, grouped by session. Subagents get their own trace, named after the turn that started them:

```
Claude Code - Turn 1
  Claude Generation 1            model, tokens, text and tool calls
    Tool: Agent                  input, output, real start and end
  Claude Generation 2
Claude Code - Turn 1 / general-purpose outer-agent
  Claude Generation 1
    Tool: Agent
  Claude Generation 2
```

Langfuse calculates the cost from the model and the tokens.

## Be quick: Claude Code deletes old logs

Claude Code keeps session logs for [30 days by default](https://code.claude.com/docs/en/data-usage.md). What is gone
can't be loaded. To keep more, raise `cleanupPeriodDays` in `~/.claude/settings.json`.

## Which tool do you need?

| | This repo | [Langfuse plugin](https://github.com/langfuse/claude-observability-plugin) | [Langfuse AI Gateway](https://langfuse.com/docs/gateway/overview) |
|---|---|---|---|
| **Take it for** | sessions you already had | every new session | central control for a team |
| Past sessions | **yes** | no import | no, only new calls |
| New sessions | older hook, see below | **yes** | **yes** |
| Works with a Claude subscription | yes | yes | no, you log out and pay per use through your own provider account |
| Sits between you and Claude | no | no | yes |
| Budgets, guardrails, model rules | no | no | **yes** |

Read on 31 December 2026 (plugin v1.2.2). The plugin and this script work side by side: a session that Langfuse
already has is skipped.

## How it avoids lost and double turns

1. **Asks first.** Before the first turn of a session, it asks Langfuse whether the session is already there. If Langfuse
   can't be reached, it stops and marks nothing as sent.
2. **Sends in small batches**, oldest sessions first, at most 1,000 events per run. Observations count as
   [billable units](https://langfuse.com/docs/administration/billable-units) in Langfuse.
3. **Checks on the next run.** Turns that never arrived are sent again. Turns sent less than ten minutes ago are left
   alone, because Langfuse may not show them yet.
4. **Leaves active work alone.** Logs changed in the last two hours are skipped.

Progress is stored in `~/.claude/state/langfuse_backfill_state.json`.

## Options

| Option | Does |
|---|---|
| `--dry-run` | counts turns and events, sends nothing |
| `--project TEXT` | only projects whose folder name in `~/.claude/projects` contains `TEXT` |
| `--since`, `--until YYYY-MM-DD` | only logs last changed in this period |
| `--max-events N` | events per run, default 1,000 |
| `CC_LANGFUSE_MAX_CHARS` | cuts longer texts, default 20,000 characters |

## Limits

- Not loaded: thinking blocks, images, and prompts that never got a reply.
- Subagents are read from `<session>/subagents/`. Logs with another layout are not searched for them.
- A session that Langfuse already has in part is skipped as a whole.
- Sessions already loaded with the first version of this script are not sent again, so parallel tool calls and
  subagents stay missing there.
- Trace names differ from the plugin's.
- Tested on macOS. Elsewhere, set `LANGFUSE_SECRET_KEY` in the environment instead of the Keychain; not tested.

## Also in this repo: the older live hooks

They still work, but Langfuse's plugins do more. Take these only if you want a small script you can read in full.

| Hook | What it misses | Better choice |
|---|---|---|
| Claude Code, `scripts/install.sh` | all but one of parallel tool calls, subagents | [claude-observability-plugin](https://github.com/langfuse/claude-observability-plugin) |
| Cursor, `scripts/install_cursor.sh` | tokens, cost, tool outputs, real times | [cursor-observability-plugin](https://github.com/langfuse/cursor-observability-plugin) |

Claude Code waits for its hook after every reply: under a second normally, 4 to 6 seconds when Langfuse is down, and
longer with a large backlog. Don't run a hook and a plugin together, or every turn is traced twice.

Details: [how the hook works](docs/how-it-works.md) · [install, keys, uninstall](docs/managing.md) ·
[Cursor](docs/cursor.md) · [ideas for the data](docs/possibilities.md) · [self-hosting Langfuse](docs/self-hosting.md)

## Tests

```bash
.venv/bin/python -m unittest discover tests   # 18 tests
```

They run the real script in a throwaway home folder against a dummy Langfuse on localhost.

## Credits

`hooks/langfuse_hook.py` is Langfuse's own hook (MIT), copied **unmodified** from their
[Claude Code guide](https://langfuse.com/integrations/developer-tools/claude-code). It does the parsing and sending; the
idea of reading the logs instead of wrapping the model calls is theirs. The backfill, the wrappers, the Cursor hook and
the docs come from this repo, also MIT. See [`NOTICE`](NOTICE).

Not affiliated with Langfuse or Anthropic.
