#!/usr/bin/env python3
"""
Backfill old Claude Code transcripts into Langfuse.

Reuses the turn-assembly and emit logic from the installed langfuse_hook.py,
so backfilled sessions look identical to live-traced ones (backdated spans,
token usage, tool timelines).

Designed to run as a daily cron: each run emits at most --max-events Langfuse
observations (default 1000), oldest transcripts first, and records progress in
~/.claude/state/langfuse_backfill_state.json so it is safely re-runnable.

Emitted turns are only trusted once verified: each run starts by querying the
Langfuse API for turns emitted in previous runs ("pending") and re-queues any
that never landed (e.g. dropped export batches). Verification is deferred to
the next run so server-side ingestion lag can't cause false negatives.

Skipped automatically:
  - subagent transcripts (<session>/subagents/agent-*.jsonl)
  - sessions already traced live (present in langfuse_state.json)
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
TURN_NAME = re.compile(r"^Claude Code - Turn (\d+)$")

# Keep individual OTLP export batches small so a single huge payload can't
# time out and silently drop hundreds of spans. The OTel BatchSpanProcessor
# reads these at client creation time; setdefault keeps user overrides.
os.environ.setdefault("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", "64")
os.environ.setdefault("OTEL_BSP_SCHEDULE_DELAY", "500")
os.environ.setdefault("OTEL_BSP_EXPORT_TIMEOUT", "60000")
os.environ.setdefault("OTEL_BSP_MAX_QUEUE_SIZE", "8192")


# --- import the hook module (installed copy first, repo copy as fallback) ---
def import_hook():
    candidates = [
        Path.home() / ".claude" / "hooks",
        Path(__file__).resolve().parent.parent / "hooks",
    ]
    for d in candidates:
        if (d / "langfuse_hook.py").exists():
            sys.path.insert(0, str(d))
            import langfuse_hook  # noqa: E402
            return langfuse_hook
    print("error: langfuse_hook.py not found (looked in "
          + ", ".join(str(c) for c in candidates) + ")", file=sys.stderr)
    sys.exit(1)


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


def fetch_landed_turns(session_id: str, pk: str, sk: str, host: str) -> "set[int] | None":
    """Turn numbers present in Langfuse for this session, or None if the API
    could not be reached (in which case leave pending untouched)."""
    auth = base64.b64encode(f"{pk}:{sk}".encode()).decode()
    landed: set = set()
    page = 1
    while True:
        url = (f"{host}/api/public/traces?sessionId="
               f"{urllib.parse.quote(session_id)}&limit=100&page={page}")
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
        try:
            data = json.load(urllib.request.urlopen(req, timeout=30))
        except Exception as e:
            print(f"warn: verify query failed for {session_id[:8]}: {e}", file=sys.stderr)
            return None
        for tr in data.get("data", []):
            m = TURN_NAME.match(tr.get("name") or "")
            if m:
                landed.add(int(m.group(1)))
        meta = data.get("meta", {})
        if page >= int(meta.get("totalPages") or 1):
            return landed
        page += 1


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
    verified = requeued = 0
    for k, fstate in files_state.items():
        pending = fstate.get("pending") or []
        if not pending:
            continue
        landed = fetch_landed_turns(Path(k).stem, public_key, secret_key, host)
        if landed is None:
            continue  # API unreachable; try again next run
        confirmed = set(fstate.get("confirmed") or [])
        ok = [t for t in pending if t in landed]
        missing = [t for t in pending if t not in landed]
        confirmed.update(ok)
        verified += len(ok)
        requeued += len(missing)
        fstate["confirmed"] = sorted(confirmed)
        fstate["pending"] = []  # missing turns simply become eligible again
        fstate["updated"] = datetime.now(timezone.utc).isoformat()
    if verified or requeued:
        print(f"verify: {verified} turns confirmed in Langfuse, "
              f"{requeued} re-queued (never landed)")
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

            turns = hook.build_turns(parse_transcript(path))
            fstate["total_turns"] = len(turns)

            if len(done_turns) >= len(turns):
                fstate["updated"] = datetime.now(timezone.utc).isoformat()
                files_state[fkey] = fstate
                run_files_done += 1
                continue

            for i, turn in enumerate(turns):
                turn_no = i + 1
                if turn_no in done_turns:
                    continue
                cost = turn_event_count(hook, turn)
                if run_events > 0 and run_events + cost > budget:
                    break
                if not args.dry_run:
                    try:
                        hook.emit_turn(langfuse, session_id, turn_no, turn, path)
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
            if len(set(fstate.get("confirmed") or []) | set(fstate.get("pending") or [])) >= len(turns):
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
          f"skipped: {skipped_done} already backfilled, {skipped_live} traced live")
    if not args.dry_run and run_turns:
        print("note: these turns are 'pending' until the next run verifies them "
              "against the Langfuse API")
    return 0


if __name__ == "__main__":
    sys.exit(main())
