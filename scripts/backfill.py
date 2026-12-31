#!/usr/bin/env python3
"""
Backfill old Claude Code transcripts into Langfuse.

Reuses the turn-assembly and emit logic from hooks/langfuse_hook.py (Langfuse's
own hook, unmodified) and adds what that version leaves out: every tool call of
a reply that Claude Code split over several rows, and the subagent transcripts
(<session>/subagents/**/agent-*.jsonl).

Designed to run as a daily cron: each run emits at most --max-events Langfuse
observations (default 1000), oldest transcripts first, and records progress in
~/.claude/state/langfuse_backfill_state.json so it is safely re-runnable.

Emitted turns are only trusted once verified: each run starts by querying the
Langfuse API for turns emitted in previous runs ("pending") and re-queues any
that never landed (e.g. dropped export batches). Verification is deferred to
the next run so server-side ingestion lag can't cause false negatives.

Skipped automatically:
  - sessions already in Langfuse (traced live, or sent from another machine)
  - sessions already backfilled and verified
  - files modified within the last 2 hours (possibly still active)

Usage:
  backfill.py [--dry-run] [--max-events N] [--project SUBSTR]
              [--since YYYY-MM-DD] [--until YYYY-MM-DD]

Requires LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY in the environment
(see backfill_cron.sh, which injects the secret from the macOS Keychain).
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROJECTS_DIR = Path.home() / ".claude" / "projects"
STATE_DIR = Path.home() / ".claude" / "state"
BACKFILL_STATE_FILE = STATE_DIR / "langfuse_backfill_state.json"
LIVE_STATE_FILE = STATE_DIR / "langfuse_state.json"

UUID_JSONL = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$"
)
ACTIVE_GRACE_S = 2 * 3600
FLUSH_EVERY_EVENTS = 100   # force-flush cadence; keeps export batches small
FLUSH_PACING_S = 0.5       # breather between flushes, avoids hammering ingestion
VERIFY_AFTER_S = 600       # a turn missing in Langfuse counts as lost only after this
TURN_NAME = re.compile(r"^Claude Code - Turn (.+)$")

# Keep individual OTLP export batches small so a single huge payload can't
# time out and silently drop hundreds of spans. The OTel BatchSpanProcessor
# reads these at client creation time; setdefault keeps user overrides.
os.environ.setdefault("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", "64")
os.environ.setdefault("OTEL_BSP_SCHEDULE_DELAY", "500")
os.environ.setdefault("OTEL_BSP_EXPORT_TIMEOUT", "60000")
os.environ.setdefault("OTEL_BSP_MAX_QUEUE_SIZE", "8192")


# --- import the hook module that ships with this script ---
def import_hook():
    try:
        import langfuse  # noqa: F401  (the hook exits silently without it)
    except ImportError as e:
        print(f"error: the Langfuse SDK is missing ({e}).\n"
              "Install it for this Python: pip install \"langfuse>=4.7,<5\"", file=sys.stderr)
        sys.exit(1)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
    import langfuse_hook
    return langfuse_hook


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_backfill_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BACKFILL_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, BACKFILL_STATE_FILE)


def migrate_entry(fstate: dict) -> dict:
    """Convert v1 entries (turns_emitted counter, trusted blindly) to v2
    (confirmed/pending turn-number lists). Old emitted turns become pending so
    the next verification pass decides what actually landed."""
    if "confirmed" in fstate or "pending" in fstate:
        return fstate
    emitted = int(fstate.get("turns_emitted", 0))
    return {
        "confirmed": [],
        "pending": list(range(1, emitted + 1)),
        "total_turns": fstate.get("total_turns"),
        "updated": fstate.get("updated"),
    }


def first_timestamp(path: Path) -> "str | None":
    """Time of the first transcript row, or None (file gone, no timestamps)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    ts = json.loads(line).get("timestamp")
                except Exception:
                    continue
                if isinstance(ts, str) and ts:
                    return ts
    except OSError:
        pass
    return None


def fetch_root_names(path: Path, pk: str, sk: str, host: str) -> "list[str] | None":
    """Names of the traces Langfuse holds for this session, or None if it could
    not be asked."""
    auth = base64.b64encode(f"{pk}:{sk}".encode()).decode()

    def get(endpoint: str, query: dict) -> dict:
        url = f"{host.rstrip('/')}/api/public/{endpoint}?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)

    def names_v2() -> list:
        query = {"sessionId": path.stem, "isRootObservation": "true",
                 "fields": "core,basic", "limit": 1000,
                 "toStartTime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        since = first_timestamp(path)
        if since:
            query["fromStartTime"] = since
        names: list = []
        while True:
            data = get("v2/observations", query)
            names += [row.get("name") or "" for row in data.get("data", [])]
            cursor = (data.get("meta") or {}).get("cursor")
            if not cursor:
                return names
            query["cursor"] = cursor

    def names_v1() -> list:
        names: list = []
        page = 1
        while True:
            data = get("traces", {"sessionId": path.stem, "limit": 100, "page": page})
            names += [row.get("name") or "" for row in data.get("data", [])]
            if page >= int((data.get("meta") or {}).get("totalPages") or 1):
                return names
            page += 1

    try:
        try:
            return names_v2()
        except urllib.error.HTTPError as e:
            if e.code not in (400, 404, 405, 501):
                raise
            # Self-hosted Langfuse v3 has only the old endpoint. Langfuse Cloud
            # removed it on 2026-11-16.
            return names_v1()
    except Exception as e:
        print(f"warn: could not ask Langfuse about {path.stem[:8]}: {e}", file=sys.stderr)
        return None


def landed_turns(names: list) -> set:
    """Labels of the backfilled turns among these trace names."""
    labels = (m.group(1) for m in map(TURN_NAME.match, names) if m)
    return {int(label) if label.isdigit() else label for label in labels}


def is_fresh(fstate: dict) -> bool:
    """True if the last turns were sent so recently that Langfuse may not show
    them yet."""
    try:
        sent = datetime.fromisoformat(fstate["updated"])
        return (datetime.now(timezone.utc) - sent).total_seconds() < VERIFY_AFTER_S
    except Exception:
        return False


def turn_event_count(hook, turn) -> int:
    """Observations emit_turn will create: 1 turn span + 1 generation per
    assistant message + 1 tool observation per tool_use."""
    n = 1 + len(turn.assistant_msgs)
    for am in turn.assistant_msgs:
        n += len(hook.iter_tool_uses(hook.get_content(am)))
    return n


def parse_transcript(path: Path) -> list:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        print(f"warn: cannot read {path}: {e}", file=sys.stderr)
        return []
    msgs = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            msgs.append(obj)
    return msgs


def merge_split_replies(hook, rows: list) -> list:
    """Give every assistant row all content blocks its reply has had so far.

    Claude Code writes one row per content block (text, each tool call), all
    with the same message id. The hook keeps only the last row per id, which
    would drop every parallel tool call but one. With the blocks collected
    here, that last row holds the whole reply.
    """
    replies: dict = {}  # message id -> (blocks so far, time of the first tool call)
    out = []
    for row in rows:
        role = hook.get_role(row)
        if role == "user" and not hook.is_tool_result(row):
            replies = {}  # a new prompt starts a new turn
        message_id = hook.get_message_id(row) if role == "assistant" else None
        content = hook.get_content(row)
        if message_id and isinstance(content, list):
            blocks, tool_ts = replies.get(message_id, ([], None))
            blocks = blocks + [b for b in content if b not in blocks]
            if tool_ts is None and hook.iter_tool_uses(content):
                tool_ts = row.get("timestamp")
            replies[message_id] = (blocks, tool_ts)
            # The hook starts all tools of a reply at the row's time. Use the
            # first tool call, or a fast tool would end before it starts.
            row = {**row, "timestamp": tool_ts or row.get("timestamp"),
                   "message": {**row["message"], "content": blocks}}
        out.append(row)
    return out


def session_units(hook, path: Path) -> list:
    """Everything to send for one session, as (label, turn, transcript path).

    A main turn is labelled with its number. A subagent run gets its own trace
    in the same session, labelled after the turn it started in, for example
    "2 / Explore abc".
    """
    def turns_of(transcript: Path) -> list:
        return hook.build_turns(merge_split_replies(hook, parse_transcript(transcript)))

    main_turns = turns_of(path)
    units = [[(n, turn, path)] for n, turn in enumerate(main_turns, 1)]
    if not units:
        return []
    for transcript in sorted((path.parent / path.stem / "subagents").rglob("agent-*.jsonl")):
        agent_type = load_json(transcript.with_suffix(".meta.json")).get("agentType")
        name = f"{agent_type or 'subagent'} {transcript.stem[len('agent-'):]}"
        for run, turn in enumerate(turns_of(transcript), 1):
            started = hook.parse_ts(turn.user_msg)
            parent = 1
            for n, main_turn in enumerate(main_turns, 1):
                turn_start = hook.parse_ts(main_turn.user_msg)
                if started and turn_start and turn_start <= started:
                    parent = n
            label = f"{parent} / {name}" + (f" #{run}" if run > 1 else "")
            units[parent - 1].append((label, turn, transcript))
    return [unit for group in units for unit in group]


def candidate_files(args) -> list:
    """Main-session transcripts, oldest mtime first, with filters applied."""
    since_ts = (datetime.strptime(args.since, "%Y-%m-%d").timestamp()
                if args.since else None)
    until_ts = (datetime.strptime(args.until, "%Y-%m-%d").timestamp() + 86400
                if args.until else None)
    now = time.time()

    out = []
    for project_dir in sorted(PROJECTS_DIR.iterdir()):
        if not project_dir.is_dir():
            continue
        if args.project and args.project not in project_dir.name:
            continue
        for f in project_dir.iterdir():
            if not f.is_file() or not UUID_JSONL.match(f.name):
                continue
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if since_ts and mtime < since_ts:
                continue
            if until_ts and mtime >= until_ts:
                continue
            if now - mtime < ACTIVE_GRACE_S:
                continue
            out.append((mtime, f))
    out.sort(key=lambda x: x[0])
    return [f for _, f in out]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--dry-run", action="store_true",
                    help="parse and count, send nothing to Langfuse")
    ap.add_argument("--max-events", type=int,
                    default=int(os.environ.get("CC_LANGFUSE_BACKFILL_MAX_EVENTS", "1000")),
                    help="max Langfuse observations per run (default 1000)")
    ap.add_argument("--project", help="only project dirs whose name contains this substring")
    ap.add_argument("--since", help="only transcripts modified on/after this date (YYYY-MM-DD)")
    ap.add_argument("--until", help="only transcripts modified on/before this date (YYYY-MM-DD)")
    args = ap.parse_args()

    hook = import_hook()

    public_key = os.environ.get("CC_LANGFUSE_PUBLIC_KEY") or os.environ.get("LANGFUSE_PUBLIC_KEY")
    secret_key = os.environ.get("CC_LANGFUSE_SECRET_KEY") or os.environ.get("LANGFUSE_SECRET_KEY")
    host = (os.environ.get("CC_LANGFUSE_BASE_URL")
            or os.environ.get("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com")
    if not public_key or not secret_key:
        print("error: LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY not set", file=sys.stderr)
        return 1

    backfill_state = load_json(BACKFILL_STATE_FILE)
    files_state = backfill_state.setdefault("files", {})
    for k in list(files_state.keys()):
        files_state[k] = migrate_entry(files_state[k])
    live_state = load_json(LIVE_STATE_FILE)

    # --- verification pass: settle last run's pending turns ---------------
    verified = requeued = waiting = 0
    for k, fstate in files_state.items():
        pending = fstate.get("pending") or []
        if not pending or not Path(k).exists():
            continue  # a deleted log can't be sent again, so there is nothing to settle
        names = fetch_root_names(Path(k), public_key, secret_key, host)
        if names is None:
            continue  # Langfuse could not be asked; try again next run
        landed = landed_turns(names)
        ok = [t for t in pending if t in landed]
        missing = [t for t in pending if t not in landed]
        verified += len(ok)
        fstate["confirmed"] = sorted(set(fstate.get("confirmed") or []) | set(ok), key=str)
        if is_fresh(fstate):
            waiting += len(missing)
            fstate["pending"] = missing
        else:
            requeued += len(missing)
            fstate["pending"] = []  # missing turns simply become eligible again
    if verified or requeued or waiting:
        print(f"verify: {verified} turns confirmed in Langfuse, "
              f"{requeued} re-queued (never landed), {waiting} not visible yet")
    if not args.dry_run:
        save_backfill_state(backfill_state)

    langfuse = None
    if not args.dry_run:
        from langfuse import Langfuse
        langfuse = Langfuse(public_key=public_key, secret_key=secret_key, host=host)

    budget = args.max_events
    run_events = run_turns = run_files_done = 0
    skipped_live = skipped_done = 0
    last_flush = 0
    unreachable = False

    def maybe_flush(force: bool = False) -> None:
        nonlocal last_flush
        if langfuse is None:
            return
        if force or run_events - last_flush >= FLUSH_EVERY_EVENTS:
            try:
                langfuse.flush()
            except Exception as e:
                print(f"warn: flush failed: {type(e).__name__}: {e}", file=sys.stderr)
            last_flush = run_events
            time.sleep(FLUSH_PACING_S)

    try:
        for path in candidate_files(args):
            session_id = path.stem
            fkey = str(path)

            fstate = files_state.get(fkey)
            if fstate is None:
                fstate = {"confirmed": [], "pending": [], "total_turns": None}
            done_turns = set(fstate.get("confirmed") or []) | set(fstate.get("pending") or [])

            total = fstate.get("total_turns")
            if total is not None and len(done_turns) >= total:
                skipped_done += 1
                continue
            # already traced live (state key survives ~30 days; best effort)
            if hook.state_key(session_id, str(path)) in live_state:
                skipped_live += 1
                continue
            # The state key above is gone after 30 days, and another machine or
            # Langfuse's own plugin may have traced it. Ask before the first turn.
            if not args.dry_run and fkey not in files_state:
                names = fetch_root_names(path, public_key, secret_key, host)
                if names is None:
                    print(f"error: cannot reach Langfuse at {host}, stopping", file=sys.stderr)
                    unreachable = True
                    break
                if names:
                    skipped_live += 1
                    continue

            units = session_units(hook, path)
            fstate["total_turns"] = len(units)

            if len(done_turns) >= len(units):
                fstate["updated"] = datetime.now(timezone.utc).isoformat()
                files_state[fkey] = fstate
                run_files_done += 1
                continue

            for turn_no, turn, transcript in units:
                if turn_no in done_turns:
                    continue
                cost = turn_event_count(hook, turn)
                if run_events > 0 and run_events + cost > budget:
                    break
                if not args.dry_run:
                    try:
                        hook.emit_turn(langfuse, session_id, turn_no, turn, transcript)
                    except Exception as e:
                        print(f"warn: emit_turn failed for {path.name} turn {turn_no}: "
                              f"{type(e).__name__}: {e}", file=sys.stderr)
                        continue
                    fstate.setdefault("pending", []).append(turn_no)
                run_events += cost
                run_turns += 1
                maybe_flush()

            fstate["updated"] = datetime.now(timezone.utc).isoformat()
            files_state[fkey] = fstate
            if len(set(fstate.get("confirmed") or []) | set(fstate.get("pending") or [])) >= len(units):
                run_files_done += 1
            if not args.dry_run:
                save_backfill_state(backfill_state)

            if run_events >= budget:
                break
    finally:
        if not args.dry_run:
            maybe_flush(force=True)
            save_backfill_state(backfill_state)
            if langfuse is not None:
                try:
                    langfuse.shutdown()
                except Exception:
                    pass

    mode = "DRY RUN — " if args.dry_run else ""
    print(f"{mode}emitted {run_events} events across {run_turns} turns "
          f"({run_files_done} sessions completed); "
          f"skipped: {skipped_done} already backfilled, {skipped_live} already in Langfuse")
    if not args.dry_run and run_turns:
        print("note: these turns are 'pending' until the next run verifies them "
              "against the Langfuse API")
    return 1 if unreachable else 0


if __name__ == "__main__":
    sys.exit(main())
