#!/usr/bin/env python3
"""
Cursor Agent -> Langfuse hook.

Companion to hooks/langfuse_hook.py (Claude Code). This variant is adapted to
Cursor's `stop` hook and Cursor's *much sparser* transcript format.

What Cursor gives us (verified against real transcripts + the hooks docs):
  * The `stop` hook fires at the end of every agent turn in the CLI (cursor-agent)
    AND the IDE. Its stdin payload includes:
        conversation_id   -> stable session id across turns   (Langfuse session_id)
        transcript_path   -> path to the conversation JSONL    (null if disabled)
        model / model_id  -> the model that produced the turn  (NOT in the transcript)
        workspace_roots   -> workspace folders (used to find opt-in config)
  * The transcript JSONL rows look like:
        {"role": "user"|"assistant", "message": {"content": [ ...blocks... ]}}
        {"type": "turn_ended", "status": "success"}          # control row
    Content blocks are only `text` and `tool_use` (name + input; NO id).

What Cursor does NOT record (so we cannot forward it, unlike Claude Code):
  * per-row timestamps  -> span times are SYNTHETIC (ordered, not historical)
  * token usage / cost  -> generations carry no usage_details
  * tool_result blocks  -> tool spans have inputs but NO outputs
  * message / tool ids  -> we synthesize stable-within-turn ids

Design mirrors the Claude hook: incremental byte-offset reads, per-session state,
best-effort file lock, and a hard fail-open contract (every path exits 0; the
flush is capped on a daemon thread) so a slow/broken Langfuse can never stall or
crash a Cursor session.
"""

import json
import logging
import os
import subprocess
import sys
import threading
import time
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# --- Langfuse import (fail-open) ---
try:
    from langfuse import Langfuse, propagate_attributes
    from opentelemetry import trace as otel_trace_api
except Exception:
    sys.exit(0)

# --- Paths (Cursor-namespaced so Claude Code state is never touched) ---
STATE_DIR = Path.home() / ".cursor" / "state"
LOG_FILE = STATE_DIR / "langfuse_hook.log"
STATE_FILE = STATE_DIR / "langfuse_state.json"
LOCK_FILE = STATE_DIR / "langfuse_state.lock"

DEBUG = os.environ.get("CURSOR_LANGFUSE_DEBUG", "").lower() == "true"
try:
    MAX_CHARS = int(os.environ.get("CURSOR_LANGFUSE_MAX_CHARS", "20000"))
except ValueError:
    MAX_CHARS = 20000

# How long to wait for Cursor to finish flushing the transcript to disk. Cursor
# writes transcripts asynchronously, so at `stop` time the last turn's rows may
# not be on disk yet. We poll briefly; anything still missing is picked up on
# the next `stop` (byte offset is persisted), so this is only a latency nicety.
try:
    FLUSH_WAIT_S = float(os.environ.get("CURSOR_LANGFUSE_FLUSH_WAIT_S", "1.5"))
except ValueError:
    FLUSH_WAIT_S = 1.5

# ----------------- Logging -----------------
_logger: Optional[logging.Logger] = None


def _get_logger() -> Optional[logging.Logger]:
    global _logger
    if _logger is not None:
        return _logger
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        lg = logging.getLogger("cursor_langfuse_hook")
        lg.setLevel(logging.DEBUG if DEBUG else logging.INFO)
        if not lg.handlers:
            h = RotatingFileHandler(str(LOG_FILE), maxBytes=5_000_000, backupCount=3)
            h.setFormatter(logging.Formatter(
                "%(asctime)s [%(levelname)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            ))
            lg.addHandler(h)
        _logger = lg
        return _logger
    except Exception:
        return None


def debug(msg: str) -> None:
    if not DEBUG:
        return
    lg = _get_logger()
    if lg is not None:
        try:
            lg.debug(msg)
        except Exception:
            pass


def info(msg: str) -> None:
    lg = _get_logger()
    if lg is not None:
        try:
            lg.info(msg)
        except Exception:
            pass


# ----------------- State locking (best-effort) -----------------
class FileLock:
    def __init__(self, path: Path, timeout_s: float = 2.0):
        self.path = path
        self.timeout_s = timeout_s
        self._fh = None
        self.acquired = False

    def __enter__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")
        try:
            import fcntl  # Unix only
        except ImportError:
            return self
        deadline = time.time() + self.timeout_s
        try:
            while True:
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.acquired = True
                    return self
                except BlockingIOError:
                    if time.time() > deadline:
                        raise TimeoutError(
                            f"could not acquire {self.path} within {self.timeout_s}s"
                        )
                    time.sleep(0.05)
        except BaseException:
            try:
                self._fh.close()
            except Exception:
                pass
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            import fcntl
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._fh.close()
        except Exception:
            pass


def load_state() -> Dict[str, Any]:
    try:
        if not STATE_FILE.exists():
            return {}
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: Dict[str, Any]) -> None:
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        for k in list(state.keys()):
            entry = state.get(k)
            if not isinstance(entry, dict):
                continue
            updated = entry.get("updated")
            if not isinstance(updated, str):
                continue
            try:
                ts = datetime.fromisoformat(updated.replace("Z", "+00:00"))
            except Exception:
                continue
            if ts < cutoff:
                del state[k]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        debug(f"save_state failed: {e}")


def state_key(session_id: str, transcript_path: str) -> str:
    raw = f"{session_id}::{transcript_path}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ----------------- Hook payload + config -----------------
def read_hook_payload() -> Dict[str, Any]:
    try:
        data = sys.stdin.read()
        debug(f"stdin received {len(data)} chars")
        if not data.strip():
            return {}
        parsed = json.loads(data)
        if isinstance(parsed, dict):
            debug(f"payload top-level keys: {sorted(parsed.keys())}")
            return parsed
        return {}
    except Exception as e:
        debug(f"read_hook_payload exception: {e!r}")
        return {}


def _parse_env_file(path: Path) -> Dict[str, str]:
    """Parse a minimal KEY=VALUE .env file (no interpolation, `#` comments)."""
    out: Dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                out[k] = v
    except Exception as e:
        debug(f"_parse_env_file({path}) failed: {e}")
    return out


def resolve_config(payload: Dict[str, Any]) -> Dict[str, str]:
    """
    Public (non-secret) config resolution, most specific wins:
      1. process environment
      2. <workspace_root>/.cursor/langfuse.env   (per-project opt-in)
      3. ~/.cursor/langfuse.env                  (global default)
    Cursor does not inject env into hooks (unlike Claude Code's settings.local.json),
    so the opt-in lives in a file the hook reads. The SECRET is never read here.
    """
    cfg: Dict[str, str] = {}

    # global first (lowest precedence)
    global_file = Path.home() / ".cursor" / "langfuse.env"
    if global_file.exists():
        cfg.update(_parse_env_file(global_file))

    # per-project override
    roots = payload.get("workspace_roots")
    if isinstance(roots, list):
        for root in roots:
            try:
                proj_file = Path(root).expanduser() / ".cursor" / "langfuse.env"
            except Exception:
                continue
            if proj_file.exists():
                cfg.update(_parse_env_file(proj_file))
                break

    # process env wins
    for k in ("TRACE_TO_LANGFUSE", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_BASE_URL",
              "LANGFUSE_SECRET_KEY", "CURSOR_LANGFUSE_KEYCHAIN_ITEM"):
        v = os.environ.get(k)
        if v:
            cfg[k] = v

    return cfg


def resolve_secret(cfg: Dict[str, str]) -> Optional[str]:
    """
    Secret resolution that keeps the key out of files/settings/git:
      1. LANGFUSE_SECRET_KEY from env/config (if the user chose to provide it)
      2. macOS Keychain (only touched here, only when tracing is enabled)
    """
    if cfg.get("LANGFUSE_SECRET_KEY"):
        return cfg["LANGFUSE_SECRET_KEY"]

    item = cfg.get("CURSOR_LANGFUSE_KEYCHAIN_ITEM") or "LANGFUSE_SECRET_KEY"
    user = os.environ.get("USER") or ""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-a", user, "-s", item, "-w"],
            capture_output=True, text=True, timeout=5,
        )
        if proc.returncode == 0:
            secret = proc.stdout.strip()
            return secret or None
        debug(f"keychain lookup for {item!r} returned {proc.returncode}")
    except FileNotFoundError:
        debug("`security` not found (non-macOS?); no Keychain fallback")
    except Exception as e:
        debug(f"keychain lookup failed: {e}")
    return None


def resolve_transcript(payload: Dict[str, Any]) -> Optional[Path]:
    tp = payload.get("transcript_path")
    if isinstance(tp, str) and tp:
        try:
            return Path(tp).expanduser().resolve()
        except Exception:
            return None
    # Fallback: reconstruct from ~/.cursor/projects/<encoded>/agent-transcripts/<id>[/<id>].jsonl
    conv = payload.get("conversation_id")
    roots = payload.get("workspace_roots")
    if not isinstance(conv, str) or not conv or not isinstance(roots, list) or not roots:
        return None
    try:
        encoded = str(roots[0]).strip("/").replace("/", "-")
        base = Path.home() / ".cursor" / "projects" / encoded / "agent-transcripts"
        nested = base / conv / f"{conv}.jsonl"
        if nested.exists():
            return nested
        flat = base / f"{conv}.jsonl"
        if flat.exists():
            return flat
    except Exception:
        return None
    return None


def extract_model_info(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Pull model identity from the `stop` payload (the transcript has none).

    The payload carries both a human-readable `model` slug (e.g.
    "claude-opus-4-7-thinking-max") and a structured `model_id` (e.g.
    "claude-opus-4-7"), plus `model_params` (thinking/effort/context). Because
    `stop` fires per turn, this is captured per turn — so model *switches* mid
    conversation are tracked, not just the first model.
    """
    model_slug = payload.get("model") if isinstance(payload.get("model"), str) else None
    model_id = payload.get("model_id") if isinstance(payload.get("model_id"), str) else None

    params: Dict[str, Any] = {}
    raw_params = payload.get("model_params")
    if isinstance(raw_params, list):
        for item in raw_params:
            if isinstance(item, dict) and "id" in item:
                params[str(item["id"])] = item.get("value")

    # Prefer the descriptive slug (includes thinking/max) for "which model was
    # used"; fall back to the structured id, then a placeholder.
    display = model_slug or model_id or "cursor-agent"
    return {
        "model": display,
        "model_slug": model_slug,
        "model_id": model_id,
        "params": params,
    }


# ----------------- Transcript parsing (Cursor schema) -----------------
CONTROL_TYPES = {"turn_ended", "turn_aborted", "turn_error", "status"}


def get_role(row: Dict[str, Any]) -> Optional[str]:
    r = row.get("role")
    if r in ("user", "assistant"):
        return r
    m = row.get("message")
    if isinstance(m, dict):
        r = m.get("role")
        if r in ("user", "assistant"):
            return r
    return None


def get_content(row: Dict[str, Any]) -> Any:
    m = row.get("message")
    if isinstance(m, dict):
        return m.get("content")
    return row.get("content")


def is_turn_terminator(row: Dict[str, Any]) -> bool:
    if get_role(row) is not None:
        return False
    t = row.get("type")
    return isinstance(t, str) and t in CONTROL_TYPES


def iter_tool_uses(content: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if isinstance(content, list):
        for x in content:
            if isinstance(x, dict) and x.get("type") == "tool_use":
                out.append(x)
    return out


def extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for x in content:
            if isinstance(x, dict) and x.get("type") == "text":
                parts.append(x.get("text", ""))
            elif isinstance(x, str):
                parts.append(x)
        return "\n".join([p for p in parts if p])
    return ""


def truncate_text(s: Any, max_chars: int = MAX_CHARS) -> Tuple[str, Dict[str, Any]]:
    if s is None:
        return "", {"truncated": False, "orig_len": 0}
    if not isinstance(s, str):
        s = json.dumps(s, ensure_ascii=False)
    orig_len = len(s)
    if orig_len <= max_chars:
        return s, {"truncated": False, "orig_len": orig_len}
    head = s[:max_chars]
    return head, {
        "truncated": True,
        "orig_len": orig_len,
        "kept_len": len(head),
        "sha256": hashlib.sha256(s.encode("utf-8")).hexdigest(),
    }


# ----------------- Incremental reader -----------------
@dataclass
class SessionState:
    offset: int = 0
    buffer: str = ""
    turn_count: int = 0


def load_session_state(global_state: Dict[str, Any], key: str) -> SessionState:
    s = global_state.get(key, {})
    return SessionState(
        offset=int(s.get("offset", 0)),
        buffer=str(s.get("buffer", "")),
        turn_count=int(s.get("turn_count", 0)),
    )


def write_session_state(global_state: Dict[str, Any], key: str, ss: SessionState) -> None:
    global_state[key] = {
        "offset": ss.offset,
        "buffer": ss.buffer,
        "turn_count": ss.turn_count,
        "updated": datetime.now(timezone.utc).isoformat(),
    }


def wait_for_flush(transcript_path: Path, min_offset: int) -> None:
    """Poll briefly until the file grows past the last processed offset."""
    if FLUSH_WAIT_S <= 0:
        return
    deadline = time.time() + FLUSH_WAIT_S
    while time.time() < deadline:
        try:
            if transcript_path.stat().st_size > min_offset:
                return
        except Exception:
            return
        time.sleep(0.1)


def read_new_jsonl(transcript_path: Path, ss: SessionState) -> Tuple[List[Dict[str, Any]], SessionState]:
    if not transcript_path.exists():
        return [], ss
    try:
        file_size = transcript_path.stat().st_size
        if file_size < ss.offset:
            debug(f"transcript shrank ({file_size} < {ss.offset}); restarting")
            ss.offset = 0
            ss.buffer = ""
        with open(transcript_path, "rb") as f:
            f.seek(ss.offset)
            chunk = f.read()
            new_offset = f.tell()
    except Exception as e:
        debug(f"read_new_jsonl failed: {e}")
        return [], ss

    if not chunk:
        return [], ss

    text = chunk.decode("utf-8", errors="replace")
    combined = ss.buffer + text
    lines = combined.split("\n")
    ss.buffer = lines[-1]
    ss.offset = new_offset

    msgs: List[Dict[str, Any]] = []
    for line in lines[:-1]:
        line = line.strip()
        if not line:
            continue
        try:
            msgs.append(json.loads(line))
        except Exception:
            continue
    return msgs, ss


# ----------------- Turn assembly -----------------
@dataclass
class Turn:
    user_msg: Optional[Dict[str, Any]]
    assistant_msgs: List[Dict[str, Any]] = field(default_factory=list)


def build_turns(rows: List[Dict[str, Any]]) -> List[Turn]:
    """
    Cursor rows arrive as: user -> assistant* -> (turn_ended). A new user row or a
    turn terminator both close the current turn. There are no ids/timestamps, so
    assistant rows are taken in order (no dedupe needed — rows are append-only).
    """
    turns: List[Turn] = []
    current: Optional[Turn] = None

    def flush():
        nonlocal current
        if current is not None and current.user_msg is not None and current.assistant_msgs:
            turns.append(current)
        current = None

    for row in rows:
        if is_turn_terminator(row):
            flush()
            continue
        role = get_role(row)
        if role == "user":
            flush()
            current = Turn(user_msg=row)
            continue
        if role == "assistant":
            if current is None:
                # assistant with no preceding user (rare) — start a headless turn
                current = Turn(user_msg=None)
            current.assistant_msgs.append(row)
            continue
        # unknown row: ignore
    flush()
    return turns


# ----------------- Synthetic clock -----------------
class SyntheticClock:
    """Cursor omits per-row timestamps, so we synthesize a monotonic ordering.

    Spans are ordered but their absolute times/durations are NOT historical; they
    are anchored near the hook invocation time. This keeps the Langfuse waterfall
    readable while being honest that Cursor didn't record real timings.
    """

    def __init__(self, base: datetime, step_ms: float = 1.0):
        self._t = base
        self._step = timedelta(milliseconds=step_ms)

    def tick(self) -> datetime:
        self._t = self._t + self._step
        return self._t

    def now(self) -> datetime:
        return self._t


def _to_ns(ts: Optional[datetime]) -> Optional[int]:
    if ts is None:
        return None
    return int(ts.timestamp() * 1_000_000_000)


def _start_backdated(langfuse: "Langfuse", *, name: str, as_type: str,
                     start_time: Optional[datetime],
                     parent_otel_span: Any = None,
                     **obs_kwargs: Any) -> Any:
    """Create a Langfuse observation with an explicit OTel start_time (SDK 4.x)."""
    if not hasattr(langfuse, "_otel_tracer") or not hasattr(langfuse, "_create_observation_from_otel_span"):
        try:
            sdk_version = getattr(__import__("langfuse"), "__version__", "unknown")
        except Exception:
            sdk_version = "unknown"
        raise RuntimeError(
            f"Langfuse SDK {sdk_version} is missing _otel_tracer or "
            f"_create_observation_from_otel_span. This hook targets SDK 4.x; "
            f"pin with `pip install \"langfuse>=4.0,<5\"` or update the hook script."
        )
    start_ns = _to_ns(start_time)
    if parent_otel_span is not None:
        with otel_trace_api.use_span(parent_otel_span, end_on_exit=False):
            otel_span = langfuse._otel_tracer.start_span(name=name, start_time=start_ns)
    else:
        otel_span = langfuse._otel_tracer.start_span(name=name, start_time=start_ns)
    return langfuse._create_observation_from_otel_span(
        otel_span=otel_span,
        as_type=as_type,
        **obs_kwargs,
    )


# ----------------- Langfuse emit -----------------
def emit_turn(langfuse: "Langfuse", session_id: str, turn_num: int, turn: Turn,
              transcript_path: Path, model_info: Dict[str, Any], clock: SyntheticClock) -> None:
    user_text_raw = extract_text(get_content(turn.user_msg)) if turn.user_msg else ""
    user_text, user_text_meta = truncate_text(user_text_raw)

    last_assistant = turn.assistant_msgs[-1]
    final_assistant_text, _ = truncate_text(extract_text(get_content(last_assistant)))

    model = model_info.get("model") or "cursor-agent"
    model_params = model_info.get("params") or {}

    turn_start = clock.tick()

    # Model as a first-class, filterable trace tag so Langfuse's Traces/Sessions
    # views can slice by model (e.g. tag `model:claude-opus-4-7-thinking-max`).
    # Since `stop` fires per turn, this reflects the model actually used *that*
    # turn — model switches within a conversation show up per trace.
    tags = ["cursor", f"model:{model}"]
    model_id = model_info.get("model_id")
    if model_id and model_id != model:
        tags.append(f"model_id:{model_id}")

    with propagate_attributes(
        session_id=session_id,
        trace_name=f"Cursor Agent - Turn {turn_num}",
        tags=tags,
    ):
        trace_span = _start_backdated(
            langfuse,
            name=f"Cursor Agent - Turn {turn_num}",
            as_type="span",
            start_time=turn_start,
            input={"role": "user", "content": user_text},
            metadata={
                "source": "cursor",
                "session_id": session_id,
                "turn_number": turn_num,
                "transcript_path": str(transcript_path),
                "user_text": user_text_meta,
                "assistant_message_count": len(turn.assistant_msgs),
                "model": model,
                "model_id": model_id,
                "model_slug": model_info.get("model_slug"),
                "model_params": model_params or None,
                "timings": "synthetic",  # Cursor omits per-event timestamps
                "token_usage": "unavailable",  # Cursor transcript omits usage
            },
        )
        parent_otel_span = trace_span._otel_span

        for idx, am in enumerate(turn.assistant_msgs):
            am_text_raw = extract_text(get_content(am))
            am_text, am_text_meta = truncate_text(am_text_raw)
            tool_uses = iter_tool_uses(get_content(am))

            gen_input: Any = {"role": "user", "content": user_text} if idx == 0 else None

            gen_tool_calls = []
            for k, tu in enumerate(tool_uses):
                tu_input = tu.get("input")
                if isinstance(tu_input, str):
                    tu_input_serialized, _ = truncate_text(tu_input)
                else:
                    tu_input_serialized = tu_input
                gen_tool_calls.append({
                    "id": f"{turn_num}_{idx}_{k}",
                    "name": tu.get("name"),
                    "input": tu_input_serialized,
                })

            gen_output: Dict[str, Any] = {"role": "assistant"}
            if am_text:
                gen_output["content"] = am_text
            if gen_tool_calls:
                gen_output["tool_calls"] = gen_tool_calls

            gen_start = clock.tick()
            gen_span = _start_backdated(
                langfuse,
                name=f"Cursor Generation {idx + 1}",
                as_type="generation",
                start_time=gen_start,
                parent_otel_span=parent_otel_span,
                model=model,
                input=gen_input,
                output=gen_output,
                metadata={
                    "assistant_index": idx,
                    "assistant_text": am_text_meta,
                    "tool_count": len(tool_uses),
                    "model_params": model_params or None,
                    # Cursor transcript carries no usage; no usage_details forwarded.
                },
            )

            for k, tu in enumerate(tool_uses):
                tname = tu.get("name") or "unknown"
                tinput_raw = tu.get("input")
                if isinstance(tinput_raw, str):
                    tinput, tinput_meta = truncate_text(tinput_raw)
                else:
                    tinput, tinput_meta = tinput_raw, None

                tool_start = clock.tick()
                tool_span = _start_backdated(
                    langfuse,
                    name=f"Tool: {tname}",
                    as_type="tool",
                    start_time=tool_start,
                    parent_otel_span=gen_span._otel_span,
                    input=tinput,
                    metadata={
                        "tool_name": tname,
                        "tool_id": f"{turn_num}_{idx}_{k}",
                        "input_meta": tinput_meta,
                        # Cursor does not record tool results in the transcript.
                        "output_available": False,
                    },
                )
                tool_span.end(end_time=_to_ns(clock.tick()))

            gen_span.end(end_time=_to_ns(clock.tick()))

        trace_span.update(output={"role": "assistant", "content": final_assistant_text})
        trace_span.end(end_time=_to_ns(clock.tick()))


# ----------------- Main -----------------
def main() -> int:
    start = time.time()
    debug("Cursor hook started")

    payload = read_hook_payload()
    cfg = resolve_config(payload)

    if cfg.get("TRACE_TO_LANGFUSE", "").lower() != "true":
        # Not opted in -> true no-op, and (importantly) no Keychain access.
        debug("TRACE_TO_LANGFUSE not 'true'; exiting without side effects.")
        return 0

    public_key = cfg.get("LANGFUSE_PUBLIC_KEY")
    host = cfg.get("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com"
    if not public_key:
        debug("Missing LANGFUSE_PUBLIC_KEY; exiting.")
        return 0

    secret_key = resolve_secret(cfg)
    if not secret_key:
        info("Tracing enabled but no Langfuse secret found (env or Keychain); exiting.")
        return 0

    session_id = payload.get("conversation_id") or payload.get("session_id")
    transcript_path = resolve_transcript(payload)
    if not session_id or not transcript_path:
        debug("Missing conversation_id or transcript_path; exiting.")
        return 0

    model_info = extract_model_info(payload)

    langfuse = None
    try:
        langfuse = Langfuse(public_key=public_key, secret_key=secret_key, host=host)
    except Exception:
        return 0

    try:
        with FileLock(LOCK_FILE):
            state = load_state()
            key = state_key(session_id, str(transcript_path))
            ss = load_session_state(state, key)

            wait_for_flush(transcript_path, ss.offset)

            if not transcript_path.exists():
                debug(f"Transcript path does not exist: {transcript_path}")
                write_session_state(state, key, ss)
                save_state(state)
                return 0

            msgs, ss = read_new_jsonl(transcript_path, ss)
            if not msgs:
                write_session_state(state, key, ss)
                save_state(state)
                return 0

            turns = build_turns(msgs)
            if not turns:
                write_session_state(state, key, ss)
                save_state(state)
                return 0

            clock = SyntheticClock(datetime.now(timezone.utc) - timedelta(seconds=1))

            emitted = 0
            for t in turns:
                emitted += 1
                turn_num = ss.turn_count + emitted
                try:
                    emit_turn(langfuse, session_id, turn_num, t, transcript_path, model_info, clock)
                except Exception as e:
                    info(f"emit_turn failed: {type(e).__name__}: {e}")

            ss.turn_count += emitted
            write_session_state(state, key, ss)
            save_state(state)

        dur = time.time() - start
        info(f"Processed {emitted} turns in {dur:.2f}s (session={session_id}, model={model_info.get('model')})")
        return 0

    except TimeoutError as e:
        debug(f"lock timeout, skipping: {e}")
        return 0
    except Exception as e:
        debug(f"Unexpected failure: {e}")
        return 0
    finally:
        if langfuse is not None:
            try:
                def _flush_and_shutdown():
                    try:
                        langfuse.flush()
                    except Exception:
                        pass
                    langfuse.shutdown()
                t = threading.Thread(target=_flush_and_shutdown, daemon=True)
                t.start()
                t.join(5.0)
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
