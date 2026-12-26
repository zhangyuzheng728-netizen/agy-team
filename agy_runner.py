"""Subprocess wrapper around `agy -p` matching verified Step 0 output schemas.

Verified schemas:
- `--output-format json`:
    {"conversation_id": "...", "status": "SUCCESS", "response": "...", ...}
- `--output-format stream-json` (NDJSON):
    {"event": "init", "conversation_id": "...", "init": {...}}
    {"event": "step_update", "step_update": {"conversation_id": "...", "text_delta": "...", ...}}
    {"event": "result", "result": {"conversation_id": "...", "status": "SUCCESS", "response": "...", ...}}
- `--print-timeout` requires a Go duration unit (e.g. `30s`, `300s`).
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable

import protocol
import contextlib

ALLOWED_MODES = ("plan", "accept-edits", "auto")
_WATCHDOG_GRACE_SEC = 15.0
_TOOL_HINT_MAX_LEN = 50
_TOOL_PATH_KEYS = (
    "path",
    "file_path",
    "filepath",
    "file",
    "filename",
    "target_file",
    "AbsolutePath",
    "Path",
    "directory",
    "dir",
    "SearchPath",
    "SearchDirectory",
    "cwd",
    "repo",
)
_TOOL_SAFE_KEYS = _TOOL_PATH_KEYS + (
    "command",
    "CommandLine",
    "cmd",
    "query",
    "Query",
    "pattern",
    "url",
    "Url",
    "uri",
    "name",
)


def _format_timeout(timeout: int | float | str) -> str:
    if isinstance(timeout, str):
        val = timeout.strip()
        if val and val[-1] in ("s", "m", "h"):
            return val
        return f"{max(1, int(float(val)))}s"
    return f"{max(1, int(timeout))}s"


def _resolve_cmd_prefix(agy_bin: str | None) -> list[str]:
    target = agy_bin or os.environ.get("AGY_BIN", "agy")
    if target.lower().endswith(".py"):
        return [sys.executable, target]
    resolved = shutil.which(target) or target
    return [resolved]


def _extract_conversation_id(obj: dict) -> str | None:
    top_id = obj.get("conversation_id")
    if isinstance(top_id, str) and top_id:
        return top_id
    for key in ("step_update", "result"):
        nested = obj.get(key)
        if isinstance(nested, dict):
            nested_id = nested.get("conversation_id")
            if isinstance(nested_id, str) and nested_id:
                return nested_id
    return None


class AgyRunResult(tuple):
    """4-tuple (exit_code, text, conversation_id, raw_error) carrying optional `.usage` metadata."""

    usage: dict[str, Any]

    def __new__(
        cls,
        values: tuple[int, str, str | None, str],
        *,
        usage: dict[str, Any] | None = None,
    ) -> "AgyRunResult":
        inst = super().__new__(cls, values)
        inst.usage = usage if isinstance(usage, dict) else _empty_usage()
        return inst

    @property
    def exit_code(self) -> int:
        return self[0]

    @property
    def text(self) -> str:
        return self[1]

    @property
    def conversation_id(self) -> str | None:
        return self[2]

    @property
    def raw_error(self) -> str:
        return self[3]


def _empty_usage(source: str = "none") -> dict[str, Any]:
    return {
        "source": source,
        "calls": 0,
        "fresh_in": 0,
        "cache_read": 0,
        "output_tokens": 0,
        "thinking_tokens": None,
        "cache_hit_ratio": None,
        "tool_calls": 0,
        "think_chars": 0,
        "models": [],
    }


def _to_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return max(0, val)
    return None


def _compute_cache_hit_ratio(fresh_in: int, cache_read: int) -> float | None:
    denom = fresh_in + cache_read
    if denom <= 0:
        return None
    return round(cache_read / denom, 4)


def _resolve_transcript_path(conversation_id: str | None) -> Path | None:
    if not conversation_id or not isinstance(conversation_id, str):
        return None
    cid = conversation_id.strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return None
    env_dir = os.environ.get("AGY_BRAIN_DIR", "").strip()
    base = Path(env_dir) if env_dir else (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    return base / cid / ".system_generated" / "logs" / "transcript.jsonl"


def _count_file_lines(path: Path | None) -> int:
    if path is None or not path.is_file():
        return 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _parse_transcript_delta(path: Path | None, start_line: int = 0) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return None
    if start_line < 0:
        start_line = 0
    if start_line >= len(lines):
        return None

    calls = 0
    fresh_in = 0
    cache_read = 0
    output_tokens = 0
    tool_calls = 0
    think_chars = 0
    models: list[str] = []

    for raw in lines[start_line:]:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        in_tok = _to_nonneg_int(obj.get("input_tokens"))
        cr_tok = _to_nonneg_int(obj.get("cache_read_tokens"))
        out_tok = _to_nonneg_int(obj.get("output_tokens"))
        is_planner = obj.get("type") == "PLANNER_RESPONSE"
        if not is_planner and in_tok is None and cr_tok is None and out_tok is None:
            continue
        calls += 1
        fresh_in += in_tok or 0
        cache_read += cr_tok or 0
        output_tokens += out_tok or 0
        tc = obj.get("tool_calls")
        if isinstance(tc, list):
            tool_calls += len(tc)
        th = obj.get("thinking")
        if isinstance(th, str):
            think_chars += len(th)
        model_name = obj.get("model")
        if isinstance(model_name, str) and model_name.strip():
            m = model_name.strip()
            if m not in models:
                models.append(m)

    if calls == 0:
        return None
    return {
        "source": "transcript",
        "calls": calls,
        "fresh_in": fresh_in,
        "cache_read": cache_read,
        "output_tokens": output_tokens,
        "thinking_tokens": None,
        "cache_hit_ratio": _compute_cache_hit_ratio(fresh_in, cache_read),
        "tool_calls": tool_calls,
        "think_chars": think_chars,
        "models": models,
    }


def _normalize_result_usage(
    raw_usage: Any,
    num_turns: Any = None,
    transcript_delta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if isinstance(raw_usage, dict):
        in_val = _to_nonneg_int(raw_usage.get("input_tokens", raw_usage.get("fresh_in")))
        cr_val = _to_nonneg_int(raw_usage.get("cache_read_tokens", raw_usage.get("cache_read")))
        out_val = _to_nonneg_int(raw_usage.get("output_tokens"))
        if in_val is not None or cr_val is not None or out_val is not None:
            fresh_in = in_val or 0
            cache_read = cr_val or 0
            output_tokens = out_val or 0
            think_val = _to_nonneg_int(raw_usage.get("thinking_tokens"))
            turns_int = _to_nonneg_int(num_turns)
            calls = (
                int(transcript_delta["calls"])
                if transcript_delta and transcript_delta.get("calls", 0) > 0
                else (turns_int if turns_int and turns_int > 0 else 1)
            )
            return {
                "source": "result_usage",
                "calls": calls,
                "fresh_in": fresh_in,
                "cache_read": cache_read,
                "output_tokens": output_tokens,
                "thinking_tokens": think_val,
                "cache_hit_ratio": _compute_cache_hit_ratio(fresh_in, cache_read),
                "tool_calls": int(transcript_delta.get("tool_calls", 0)) if transcript_delta else 0,
                "think_chars": int(transcript_delta.get("think_chars", 0)) if transcript_delta else 0,
                "models": list(transcript_delta.get("models", [])) if transcript_delta else [],
            }
    if transcript_delta is not None:
        return transcript_delta
    return _empty_usage("none")


def _extract_json_obj_from_stdout(stdout_text: str) -> dict | None:
    stripped = stdout_text.strip()
    if stripped:
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    for line in reversed(stdout_text.splitlines()):
        candidate = line.strip()
        if not (candidate.startswith("{") and candidate.endswith("}")):
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and ("response" in obj or "conversation_id" in obj):
            return obj
    return None


def _parse_json_stdout(stdout_text: str) -> tuple[str | None, str | None, str | None, bool]:
    obj = _extract_json_obj_from_stdout(stdout_text)
    if obj is None:
        return (None, None, None, False)
    return (
        obj.get("response") if isinstance(obj.get("response"), str) else None,
        _extract_conversation_id(obj),
        obj.get("status") if isinstance(obj.get("status"), str) else None,
        True,
    )


def _clean_one_line(text: str) -> str:
    return " ".join(text.split())


def _truncate_hint(text: str, *, is_path: bool = False, max_len: int = _TOOL_HINT_MAX_LEN) -> str:
    cleaned = _clean_one_line(text)
    if len(cleaned) <= max_len:
        return cleaned
    if is_path:
        base = os.path.basename(cleaned.rstrip("\\/"))
        if base and len(base) <= max_len:
            return base
        return "..." + cleaned[-(max_len - 3) :]
    return cleaned[: max_len - 3] + "..."


def _extract_tool_hint(payload: object, max_len: int = _TOOL_HINT_MAX_LEN) -> str:
    if isinstance(payload, str):
        stripped = payload.lstrip()
        if not stripped.startswith("{"):
            return ""
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            return ""
    if not isinstance(payload, dict):
        return ""
    for key in _TOOL_SAFE_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return _truncate_hint(val, is_path=(key in _TOOL_PATH_KEYS), max_len=max_len)
    return ""


def _extract_single_tool_use(item: dict) -> tuple[str, str, str] | None:
    func = item.get("function") if isinstance(item.get("function"), dict) else None
    raw_name = item.get("name") or item.get("tool_name")
    if not isinstance(raw_name, str) and isinstance(item.get("tool"), str):
        raw_name = item.get("tool")
    if not isinstance(raw_name, str) and func is not None:
        raw_name = func.get("name")
    if not isinstance(raw_name, str):
        return None
    name = _clean_one_line(raw_name)[:40]
    if not name:
        return None

    args_obj: object = None
    for key in ("input", "arguments", "args", "params", "parameters"):
        if key in item and item.get(key) is not None:
            args_obj = item.get(key)
            break
    if args_obj is None and func is not None and func.get("arguments") is not None:
        args_obj = func.get("arguments")
    if args_obj is None:
        args_obj = item
    hint = _extract_tool_hint(args_obj)
    return ("tool", name, hint)


def _extract_tool_events(obj: dict) -> list[tuple[str, str, str]]:
    events: list[tuple[str, str, str]] = []
    ev = obj.get("event") or obj.get("type")

    if ev in ("tool_use", "tool_call"):
        candidate: dict | None = None
        for key in ("tool_use", "tool_call", "tool"):
            val = obj.get(key)
            if isinstance(val, dict):
                candidate = val
                break
        if candidate is None:
            candidate = obj
        parsed = _extract_single_tool_use(candidate)
        if parsed is not None:
            events.append(parsed)
    elif ev == "tool_result":
        payload = obj.get("tool_result") if isinstance(obj.get("tool_result"), dict) else obj
        raw_name = payload.get("name") or payload.get("tool_name") or obj.get("name") or obj.get("tool_name") or "tool_result"
        name = _clean_one_line(str(raw_name))[:40] or "tool_result"
        hint = "error" if payload.get("is_error") else "done"
        events.append(("tool_result", name, hint))
    elif ev == "step_update" and isinstance(obj.get("step_update"), dict):
        upd = obj["step_update"]
        matched = False
        for key in ("tool_use", "tool_call"):
            val = upd.get(key)
            if isinstance(val, dict):
                parsed = _extract_single_tool_use(val)
                if parsed is not None:
                    events.append(parsed)
                    matched = True
        if not matched:
            step_type = upd.get("step_type")
            if step_type in ("tool_use", "tool_call") or isinstance(upd.get("tool_name"), str):
                parsed = _extract_single_tool_use(upd)
                if parsed is not None:
                    events.append(parsed)
            elif step_type == "tool_result" or isinstance(upd.get("tool_result"), dict):
                payload = upd.get("tool_result") if isinstance(upd.get("tool_result"), dict) else upd
                raw_name = payload.get("name") or payload.get("tool_name") or upd.get("name") or upd.get("tool_name") or "tool_result"
                name = _clean_one_line(str(raw_name))[:40] or "tool_result"
                hint = "error" if payload.get("is_error") else "done"
                events.append(("tool_result", name, hint))

    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else obj.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("tool_use", "tool_call"):
                parsed = _extract_single_tool_use(block)
                if parsed is not None:
                    events.append(parsed)
            elif btype == "tool_result":
                raw_name = block.get("name") or block.get("tool_name") or "tool_result"
                name = _clean_one_line(str(raw_name))[:40] or "tool_result"
                hint = "error" if block.get("is_error") else "done"
                events.append(("tool_result", name, hint))

    return events


def _tool_detail_target(tool_name: str, hint: str) -> str:
    """Derive a bounded observable detail target from a tool event hint only."""
    if not isinstance(hint, str) or not hint.strip():
        return ""
    name = str(tool_name or "").lower()
    kind = "command" if any(tok in name for tok in ("command", "shell", "exec", "terminal", "bash")) else "path"
    return protocol.sanitize_detail_target(hint, kind=kind)


def _call_activity_callback(callback: Callable[..., None], state: str, detail: str) -> None:
    """Call on_activity(state[, detail]) while staying backward compatible with 1-arg callbacks."""
    try:
        sig = inspect.signature(callback)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(positional) >= 2:
            callback(state, detail)
        else:
            callback(state)
    except (TypeError, ValueError):
        with contextlib.suppress(Exception):
            callback(state)


def validate_cli_mode_flags(cmd: list[str]) -> None:
    """Reject conflicting --mode plan + --disable-slash-commands CLI flags."""
    if "--mode" in cmd:
        idx = cmd.index("--mode")
        mode = cmd[idx + 1] if idx + 1 < len(cmd) else ""
        if mode == "plan" and "--disable-slash-commands" in cmd:
            raise ValueError("invalid CLI args: --mode plan conflicts with --disable-slash-commands")


def _parse_timeout_seconds(timeout: int | float | str | None) -> float:
    if timeout is None or isinstance(timeout, bool):
        return 0.0
    if isinstance(timeout, str):
        val = timeout.strip()
        if not val:
            return 0.0
        unit = val[-1]
        try:
            if unit in ("m", "h"):
                secs = float(val[:-1]) * (60.0 if unit == "m" else 3600.0)
            elif unit == "s":
                secs = float(val[:-1])
            else:
                secs = float(val)
        except ValueError:
            return 0.0
        return max(0.0, secs)
    try:
        return max(0.0, float(timeout))
    except (TypeError, ValueError):
        return 0.0


def run_agy(
    prompt: str,
    *,
    cwd: Path | str | None = None,
    mode: str = "plan",
    model: str | None = None,
    effort: str | None = None,
    resume: str | None = None,
    json_schema: dict | str | None = None,
    timeout: int | float | str = 0,
    idle_timeout: int | float = 300,
    stream: bool = True,
    agy_bin: str | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_activity: Callable[..., None] | None = None,
    print_progress: bool = True,
    heartbeat_sec: float = 20.0,
) -> AgyRunResult:
    """Execute `agy -p` and return AgyRunResult (4-tuple + `.usage`)."""
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Unsupported mode {mode!r}; expected one of {ALLOWED_MODES}")

    timeout_seconds = _parse_timeout_seconds(timeout)
    idle_timeout_sec = max(0.0, float(idle_timeout)) if idle_timeout is not None else 0.0
    pre_transcript_lines = _count_file_lines(_resolve_transcript_path(resume)) if resume else 0

    cmd = _resolve_cmd_prefix(agy_bin) + [
        "-p",
        prompt,
        "--mode",
        mode,
        "--output-format",
        "stream-json" if stream else "json",
    ]
    if mode != "plan":
        cmd.append("--disable-slash-commands")
    if timeout_seconds > 0:
        cmd.extend(["--print-timeout", _format_timeout(timeout)])
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    if resume:
        cmd.extend(["--resume", resume])
    if json_schema is not None:
        schema_arg = (
            json.dumps(json_schema, ensure_ascii=False, separators=(",", ":"))
            if isinstance(json_schema, dict)
            else str(json_schema)
        )
        cmd.extend(["--json-schema", schema_arg])
    validate_cli_mode_flags(cmd)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        return AgyRunResult((127, "", None, f"Failed to launch agy: {exc}"), usage=_empty_usage("none"))

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        for err_line in proc.stderr:
            stderr_chunks.append(err_line)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    timed_out = threading.Event()
    idle_timed_out = threading.Event()
    stop_heartbeat = threading.Event()
    state_lock = threading.Lock()
    start_ts = time.monotonic()
    last_event_ts = start_ts
    last_output_ts = start_ts
    last_activity = "thinking"
    last_detail = ""
    last_notified_state = ""
    last_notified_ts = 0.0

    def _notify_activity(state: str, *, detail: str = "", force: bool = False) -> None:
        nonlocal last_notified_state, last_notified_ts
        if on_activity is None:
            return
        now = time.monotonic()
        if not force and state == last_notified_state and (now - last_notified_ts) < 1.0:
            return
        last_notified_state = state
        last_notified_ts = now
        with contextlib.suppress(Exception):
            _call_activity_callback(on_activity, state, detail)

    def _kill_proc() -> None:
        timed_out.set()
        stop_heartbeat.set()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()

    watchdog_delay = 0.0
    watchdog: threading.Timer | None = None
    if timeout_seconds > 0:
        watchdog_delay = max(0.1, timeout_seconds) + _WATCHDOG_GRACE_SEC
        watchdog = threading.Timer(watchdog_delay, _kill_proc)
        watchdog.daemon = True
        watchdog.start()

    conversation_id: str | None = None
    final_text: str | None = None
    result_status: str | None = None
    result_usage: Any = None
    result_num_turns: Any = None
    deltas: list[str] = []
    parsed_ok = False
    wrote_delta = False
    last_delta_ended_nl = True

    def _emit_line(line: str, *, new_activity: str | None = None) -> None:
        nonlocal last_activity, last_output_ts, last_delta_ended_nl
        with state_lock:
            if new_activity is not None:
                last_activity = new_activity
            if print_progress:
                if wrote_delta and not last_delta_ended_nl:
                    sys.stdout.write("\n")
                    last_delta_ended_nl = True
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
                last_output_ts = time.monotonic()

    heartbeat_thread: threading.Thread | None = None
    need_monitor = (print_progress and heartbeat_sec > 0) or (idle_timeout_sec > 0)
    if need_monitor:
        periods = []
        if print_progress and heartbeat_sec > 0:
            periods.append(heartbeat_sec)
        if idle_timeout_sec > 0:
            periods.append(idle_timeout_sec)
        min_period = min(periods)
        poll_interval = min(0.5, max(0.02, min_period / 4.0))

        def _heartbeat_loop() -> None:
            nonlocal last_output_ts, last_delta_ended_nl
            while not stop_heartbeat.wait(poll_interval):
                if proc.poll() is not None:
                    return
                should_kill_idle = False
                notify_state: str | None = None
                notify_detail = ""
                with state_lock:
                    if stop_heartbeat.is_set() or proc.poll() is not None:
                        return
                    now = time.monotonic()
                    idle_for = now - last_event_ts
                    if idle_timeout_sec > 0 and idle_for >= idle_timeout_sec:
                        idle_timed_out.set()
                        stop_heartbeat.set()
                        should_kill_idle = True
                    elif print_progress and heartbeat_sec > 0 and (now - last_output_ts >= heartbeat_sec):
                        elapsed = int(now - start_ts)
                        idle_disp = int(idle_for)
                        idle_limit = f"{int(round(idle_timeout_sec))}s" if idle_timeout_sec > 0 else "off"
                        if wrote_delta and not last_delta_ended_nl:
                            sys.stdout.write("\n")
                            last_delta_ended_nl = True
                        protocol.maybe_set_terminal_title(f"agy-team {last_activity}")
                        sys.stdout.write(
                            f"[agy:alive] 等待模型响应 elapsed={elapsed}s idle={idle_disp}s/{idle_limit} state={last_activity}\n"
                        )
                        sys.stdout.flush()
                        last_output_ts = now
                        notify_state = last_activity
                        notify_detail = last_detail
                if should_kill_idle:
                    if proc.poll() is None:
                        with contextlib.suppress(OSError):
                            proc.kill()
                    return
                if notify_state is not None:
                    _notify_activity(notify_state, detail=notify_detail, force=True)

        heartbeat_thread = threading.Thread(
            target=_heartbeat_loop,
            name="agy-heartbeat",
            daemon=True,
        )
        heartbeat_thread.start()

    try:
        if stream:
            if proc.stdout is not None:
                for line in proc.stdout:
                    with state_lock:
                        last_event_ts = time.monotonic()
                    stripped = line.strip()
                    if not stripped or not stripped.startswith("{"):
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    parsed_ok = True
                    cid = _extract_conversation_id(obj)
                    if cid:
                        conversation_id = cid
                    for kind, tname, thint in _extract_tool_events(obj):
                        detail = ""
                        if kind == "tool":
                            new_act = f"tool:{tname}"
                            msg = f"[agy:tool] {tname} {thint}" if thint else f"[agy:tool] {tname}"
                            detail = _tool_detail_target(tname, thint)
                            last_detail = detail
                            _emit_line(msg, new_activity=new_act)
                        else:
                            new_act = f"tool_result:{tname}"
                            msg = f"[agy:tool] {tname} ({thint})"
                            _emit_line(msg, new_activity=new_act)
                        _notify_activity(new_act, detail=detail, force=True)
                    event = obj.get("event")
                    if event == "init":
                        if print_progress:
                            _emit_line(f"[agy:init] conversation_id={conversation_id or 'unknown'}")
                        _notify_activity("thinking")
                    elif event == "step_update":
                        update = obj.get("step_update")
                        if isinstance(update, dict):
                            delta = update.get("text_delta")
                            if isinstance(delta, str) and delta:
                                deltas.append(delta)
                                with state_lock:
                                    last_activity = "streaming"
                                    if print_progress:
                                        sys.stdout.write(delta)
                                        sys.stdout.flush()
                                        wrote_delta = True
                                        last_delta_ended_nl = delta.endswith("\n")
                                        last_output_ts = time.monotonic()
                                _notify_activity("streaming")
                                if on_progress is not None:
                                    on_progress(delta)
                    elif event == "result":
                        result = obj.get("result")
                        if isinstance(result, dict):
                            if isinstance(result.get("response"), str):
                                final_text = result["response"]
                            if isinstance(result.get("status"), str):
                                result_status = result["status"]
                            rcid = result.get("conversation_id")
                            if isinstance(rcid, str) and rcid:
                                conversation_id = rcid
                            if "usage" in result:
                                result_usage = result.get("usage")
                            if "num_turns" in result:
                                result_num_turns = result.get("num_turns")
            with state_lock:
                if print_progress and wrote_delta and not last_delta_ended_nl:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    last_delta_ended_nl = True
                    last_output_ts = time.monotonic()
            text = final_text if final_text is not None else "".join(deltas)
        else:
            stdout_data = proc.stdout.read() if proc.stdout is not None else ""
            with state_lock:
                last_event_ts = time.monotonic()
            raw_obj = _extract_json_obj_from_stdout(stdout_data)
            if raw_obj is not None:
                final_text = raw_obj.get("response") if isinstance(raw_obj.get("response"), str) else None
                conversation_id = _extract_conversation_id(raw_obj)
                result_status = raw_obj.get("status") if isinstance(raw_obj.get("status"), str) else None
                result_usage = raw_obj.get("usage")
                result_num_turns = raw_obj.get("num_turns")
                parsed_ok = True
            else:
                conversation_id = None
                parsed_ok = False
            text = final_text or ""
    finally:
        stop_heartbeat.set()
        if watchdog is not None:
            watchdog.cancel()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=1.0)
        exit_code = proc.wait()
        stderr_thread.join(timeout=5.0)

    if timed_out.is_set() or idle_timed_out.is_set():
        exit_code = 124

    stderr_text = "".join(stderr_chunks).strip()
    error_parts: list[str] = []
    if idle_timed_out.is_set():
        error_parts.append(f"idle_timeout: no output from agy for {idle_timeout_sec:.0f}s")
    if timed_out.is_set():
        error_parts.append(f"Timed out waiting for agy after {watchdog_delay:.0f}s")
    if exit_code != 0:
        error_parts.append(f"exit_code={exit_code}")
    if result_status and result_status != "SUCCESS":
        error_parts.append(f"status={result_status}")
    if not parsed_ok and exit_code == 0:
        error_parts.append("Failed to parse JSON output from agy")
    if error_parts and stderr_text:
        error_parts.append(stderr_text)

    raw_error = " | ".join(error_parts)
    if (
        not timed_out.is_set()
        and not idle_timed_out.is_set()
        and exit_code == 0
        and (not result_status or result_status == "SUCCESS")
        and parsed_ok
    ):
        raw_error = ""

    try:
        t_path = _resolve_transcript_path(conversation_id or resume)
        start_line = pre_transcript_lines if (resume and (not conversation_id or conversation_id == resume)) else 0
        transcript_delta = _parse_transcript_delta(t_path, start_line=start_line)
        if resume:
            # --resume: result.usage is conversation-cumulative; ONLY the transcript increment is trustworthy.
            if transcript_delta is not None:
                usage = dict(transcript_delta)
                usage["source"] = "transcript_delta"
            else:
                usage = _empty_usage("transcript_delta")
                usage["usage_note"] = "no new LLM steps in transcript; cumulative result.usage ignored"
        elif transcript_delta is not None:
            usage = dict(transcript_delta)
        else:
            usage = _normalize_result_usage(result_usage, num_turns=result_num_turns, transcript_delta=None)
        usage["usage_source"] = usage.get("source", "none")
    except Exception:
        usage = _empty_usage("none")
        usage["usage_source"] = "none"

    return AgyRunResult((exit_code, text, conversation_id, raw_error), usage=usage)


class _WarmSessionFailure(RuntimeError):
    pass


def _warm_schema_key(schema: Any) -> str:
    if schema is None:
        return ""
    if isinstance(schema, (dict, list)):
        return json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(schema)


def _reject_slash_command_text(content: str) -> str:
    text = str(content or "")
    if not text.strip():
        raise ValueError("warm session prompt must not be empty")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("/") and len(stripped) > 1 and stripped[1].isalpha():
            raise ValueError("slash commands such as /model or /usage are rejected in warm stream-json input")
    return text


class WarmStreamSession:
    """Reusable long-lived stream-json agy session with bounded rotation and legacy fallback."""

    def __init__(
        self,
        cwd: Path | str | None = None,
        *,
        role: str = "code",
        mode: str = "accept-edits",
        model: str | None = None,
        effort: str | None = None,
        agy_bin: str | None = None,
        json_schema: dict | str | None = None,
        timeout: int | float | str = 0,
        idle_timeout: int | float = 300,
        on_progress: Callable[[str], None] | None = None,
        on_activity: Callable[..., None] | None = None,
        print_progress: bool = True,
        heartbeat_sec: float = 20.0,
        warm_ttl_sec: float = 90.0,
        max_context_tokens: int = 80000,
        max_turns: int = 12,
        connect_retries: int = 0,
        connect_backoff_sec: float = 0.2,
        connect_backoff_max_sec: float = 2.0,
    ) -> None:
        self.cwd = str(cwd) if cwd else None
        self.role = str(role or "code")
        self.mode = str(mode or "accept-edits")
        self.model = model
        self.effort = effort
        self.agy_bin = agy_bin
        self.json_schema = json_schema
        self.timeout = timeout
        self.idle_timeout = idle_timeout
        self.on_progress = on_progress
        self.on_activity = on_activity
        self.print_progress = print_progress
        self.heartbeat_sec = float(heartbeat_sec or 0.0)
        self.warm_ttl_sec = float(warm_ttl_sec or 0.0)
        self.max_context_tokens = max(0, int(max_context_tokens or 0))
        self.max_turns = max(0, int(max_turns or 0))
        self.connect_retries = max(0, int(connect_retries))
        self.connect_backoff_sec = max(0.0, float(connect_backoff_sec))
        self.connect_backoff_max_sec = max(
            self.connect_backoff_sec, float(connect_backoff_max_sec)
        )

        self._proc: subprocess.Popen[str] | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._stdout_queue: "queue.Queue[str | None] | None" = None
        self._stderr_lines: list[str] = []
        self._hb_stop = threading.Event()
        self._state_lock = threading.Lock()
        self._active_turn = False
        self._turn_started_at = time.monotonic()
        self._last_event_ts = time.monotonic()
        self._last_output_ts = time.monotonic()
        self._last_activity = "thinking"
        self._last_detail = ""
        self._last_notified_state = ""
        self._last_notified_detail = ""
        self._last_notified_ts = 0.0
        self._pending_prefix = ""
        self._just_rotated = False
        self._active_identity: tuple[Any, ...] | None = None

        self.pid: int | None = None
        self.conversation_id: str | None = None
        self.prev_result: dict[str, Any] | None = None
        self.turns_completed = 0
        self.context_tokens = 0
        self._last_used_at = time.monotonic()
        self.rotation_count = 0
        self.last_rotation_reason = ""
        self.rotation_reasons: list[str] = []
        self.fallback_count = 0
        self.reconnect_count = 0
        self.cold_start_attempts = 0
        self.rate_limit_skip_count = 0
        self.last_state_source = ""
        self.last_fallback_reason = ""

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _identity(self) -> tuple[Any, ...]:
        return (
            self.cwd,
            self.role,
            self.mode,
            self.model or "",
            self.effort or "",
            _warm_schema_key(self.json_schema),
        )

    def _build_command(self) -> list[str]:
        cmd = _resolve_cmd_prefix(self.agy_bin) + [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        # Never pass --mode plan on stream-json: with slash expansion enabled it
        # injects ~3.9k chars of /plan guidance into every USER_INPUT turn.
        if self.mode != "plan":
            cmd.extend(["--mode", self.mode])
        cmd.append("--disable-slash-commands")
        if self.model:
            cmd.extend(["--model", self.model])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if self.json_schema is not None:
            schema_arg = (
                json.dumps(self.json_schema, ensure_ascii=False, separators=(",", ":"))
                if isinstance(self.json_schema, dict)
                else str(self.json_schema)
            )
            cmd.extend(["--json-schema", schema_arg])
        if any(flag in cmd for flag in ("-p", "--print", "--prompt")):
            raise _WarmSessionFailure("warm command must not include print flags")
        validate_cli_mode_flags(cmd)
        return cmd

    def _terminate_proc(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is None and os.name == "nt":
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=5,
                )
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)

    def _pump_stdout(self, proc: subprocess.Popen[str], out_queue: "queue.Queue[str | None]") -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    out_queue.put(line)
        except Exception:
            pass
        finally:
            out_queue.put(None)

    def _pump_stderr(self, proc: subprocess.Popen[str]) -> None:
        try:
            if proc.stderr is not None:
                for line in proc.stderr:
                    self._stderr_lines.append(line.rstrip("\n")[:400])
                    if len(self._stderr_lines) > 100:
                        del self._stderr_lines[:20]
        except Exception:
            pass

    def _heartbeat_loop(self) -> None:
        stop = self._hb_stop
        while True:
            hb = self.heartbeat_sec
            poll = min(0.5, max(0.02, hb / 4.0)) if hb > 0 else 0.5
            if stop.wait(poll):
                return
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return
            now = time.monotonic()
            do_print = False
            act = "thinking"
            detail = ""
            elapsed = 0
            idle = 0
            with self._state_lock:
                if not self._active_turn or self.heartbeat_sec <= 0:
                    continue
                if now - self._last_output_ts < self.heartbeat_sec:
                    continue
                self._last_output_ts = now
                elapsed = int(now - self._turn_started_at)
                idle = int(now - self._last_event_ts)
                act = self._last_activity
                detail = self._last_detail
                do_print = self.print_progress
            if do_print:
                protocol.maybe_set_terminal_title(f"agy-team {act}")
                try:
                    sys.stdout.write(
                        f"[agy:alive] 等待模型响应 elapsed={elapsed}s idle={idle}s state={act}\n"
                    )
                    sys.stdout.flush()
                except Exception:
                    pass
            self._notify_activity(act, detail=detail, force=True)

    def _start_process(self) -> None:
        cmd = self._build_command()
        max_attempts = max(1, self.connect_retries + 1)
        proc: subprocess.Popen[str] | None = None
        last_exc: OSError | None = None
        for attempt in range(max_attempts):
            self.cold_start_attempts += 1
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=self.cwd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                break
            except OSError as exc:
                last_exc = exc
                if attempt + 1 < max_attempts and self.connect_backoff_sec > 0:
                    delay = min(
                        self.connect_backoff_max_sec,
                        self.connect_backoff_sec * (2 ** attempt),
                    )
                    time.sleep(delay)
        if proc is None:
            raise _WarmSessionFailure(f"warm_spawn_failed: {last_exc}") from last_exc
        self._proc = proc
        self.pid = proc.pid
        self._stdout_queue = queue.Queue()
        self._stderr_lines = []
        self.prev_result = None
        self.turns_completed = 0
        self.context_tokens = 0
        self.conversation_id = None
        self._active_identity = self._identity()
        self._last_used_at = time.monotonic()
        self._stdout_thread = threading.Thread(
            target=self._pump_stdout,
            args=(proc, self._stdout_queue),
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._pump_stderr,
            args=(proc,),
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()
        self._hb_stop = threading.Event()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="agy-warm-heartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()
        if self._just_rotated:
            handoff = ""
            if self.cwd:
                try:
                    handoff = protocol.read_handoff(self.cwd, max_chars=1200).strip()
                except Exception:
                    handoff = ""
            if handoff:
                self._pending_prefix = (
                    "CONTEXT CARRYOVER (new warm session after rotation; condensed prior handoff):\n"
                    + handoff
                    + "\n\n"
                )
            self._just_rotated = False

    def close(self, reason: str = "") -> None:
        self._hb_stop.set()
        proc = self._proc
        self._active_turn = False
        self._terminate_proc()
        for t in (self._stdout_thread, self._stderr_thread):
            if t is not None and t.is_alive():
                t.join(timeout=5.0)
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(Exception):
                        stream.close()
        hb = self._heartbeat_thread
        if hb is not None and hb.is_alive():
            hb.join(timeout=1.0)
        self._proc = None
        self.pid = None
        self._stdout_thread = None
        self._stderr_thread = None
        self._heartbeat_thread = None
        self._stdout_queue = None
        self.prev_result = None
        self.turns_completed = 0
        self.context_tokens = 0
        self.conversation_id = None
        self._active_identity = None
        self._pending_prefix = ""
        if reason:
            self.last_rotation_reason = reason
            self.rotation_reasons.append(reason)
            self.rotation_count += 1
            self._just_rotated = True

    def _notify_activity(self, state: str, *, detail: str = "", force: bool = False) -> None:
        if self.on_activity is None:
            return
        now = time.monotonic()
        if (
            not force
            and state == self._last_notified_state
            and detail == self._last_notified_detail
            and (now - self._last_notified_ts) < 1.0
        ):
            return
        self._last_notified_state = state
        self._last_notified_detail = detail
        self._last_notified_ts = now
        with contextlib.suppress(Exception):
            _call_activity_callback(self.on_activity, state, detail)

    def _emit_line(self, line: str) -> None:
        if not self.print_progress:
            return
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except Exception:
            pass
        with self._state_lock:
            self._last_output_ts = time.monotonic()

    @staticmethod
    def _is_quota_text(text: str) -> bool:
        low = str(text or "").lower()
        return any(
            token in low
            for token in (
                "429",
                "resource_exhausted",
                "resource exhausted",
                "quota",
                "rate limit",
                "rate_limit",
                "too many requests",
                "限流",
                "配额",
            )
        )

    def _stderr_indicates_quota(self) -> bool:
        return self._is_quota_text("\n".join(self._stderr_lines[-20:]))

    def _ensure_session(self) -> None:
        now = time.monotonic()
        if self._proc is not None:
            rc = self._proc.poll()
            if rc is not None:
                self.close("process_exited_reconnect")
                self.reconnect_count += 1
            elif self._active_identity != self._identity():
                self.close("identity_changed")
            elif self.warm_ttl_sec > 0 and now - self._last_used_at > self.warm_ttl_sec:
                self.close("warm_ttl_expired")
            elif self.max_context_tokens > 0 and self.context_tokens >= self.max_context_tokens:
                self.close("context_limit")
            elif self.max_turns > 0 and self.turns_completed >= self.max_turns:
                self.close("max_turns")
        if self._proc is None:
            self._start_process()

    def _await_result(self, timeout_sec: float, idle_timeout_sec: float) -> tuple[dict[str, Any], str]:
        proc = self._proc
        out_queue = self._stdout_queue
        if proc is None or out_queue is None:
            raise _WarmSessionFailure("warm_session_not_started")
        self._turn_started_at = time.monotonic()
        self._last_event_ts = self._turn_started_at
        self._last_output_ts = self._turn_started_at
        with self._state_lock:
            self._active_turn = True
            self._last_activity = "thinking"
            self._last_detail = ""
        deltas: list[str] = []
        conversation_id = self.conversation_id
        try:
            while True:
                now = time.monotonic()
                if timeout_sec > 0 and now - self._turn_started_at >= timeout_sec:
                    raise _WarmSessionFailure("warm_timeout")
                if idle_timeout_sec > 0 and now - self._last_event_ts >= idle_timeout_sec:
                    raise _WarmSessionFailure("warm_idle_timeout")
                try:
                    line = out_queue.get(timeout=0.1)
                except queue.Empty:
                    if proc.poll() is not None:
                        try:
                            line = out_queue.get_nowait()
                        except queue.Empty:
                            raise _WarmSessionFailure(f"warm_process_exit_{proc.returncode}")
                    else:
                        continue
                if line is None:
                    if proc.poll() is None:
                        with contextlib.suppress(Exception):
                            proc.wait(timeout=1.0)
                    rc = proc.poll()
                    if self._stderr_indicates_quota():
                        raise _WarmSessionFailure("warm_process_429_quota")
                    if rc is not None and rc != 0:
                        raise _WarmSessionFailure(f"warm_process_exit_{rc}")
                    raise _WarmSessionFailure(f"warm_broken_pipe_exit_{rc if rc is not None else 'unknown'}")
                stripped = line.strip()
                if not stripped:
                    continue
                now = time.monotonic()
                self._last_event_ts = now
                if not stripped.startswith("{"):
                    raise _WarmSessionFailure("warm_invalid_json")
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise _WarmSessionFailure("warm_invalid_json") from exc
                if not isinstance(obj, dict):
                    raise _WarmSessionFailure("warm_invalid_json")
                cid = _extract_conversation_id(obj)
                if cid:
                    conversation_id = cid
                for kind, tname, thint in _extract_tool_events(obj):
                    if kind == "tool":
                        detail = _tool_detail_target(tname, thint)
                        msg = f"[agy:tool] {tname} {thint}" if thint else f"[agy:tool] {tname}"
                        new_act = f"tool:{tname}"
                        self._emit_line(msg)
                    else:
                        detail = ""
                        msg = f"[agy:tool] {tname} ({thint})"
                        new_act = f"tool_result:{tname}"
                        self._emit_line(msg)
                    with self._state_lock:
                        self._last_activity = new_act
                        if detail:
                            self._last_detail = detail
                        self._last_output_ts = time.monotonic()
                    self._notify_activity(new_act, detail=detail, force=True)
                event = obj.get("event")
                if event == "init":
                    self._emit_line(f"[agy:init] conversation_id={conversation_id or 'unknown'}")
                    self._notify_activity("thinking")
                elif event == "step_update":
                    upd = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
                    delta = upd.get("text_delta")
                    if isinstance(delta, str) and delta:
                        deltas.append(delta)
                        with self._state_lock:
                            self._last_activity = "streaming"
                            self._last_output_ts = time.monotonic()
                        if self.print_progress:
                            try:
                                sys.stdout.write(delta)
                                sys.stdout.flush()
                            except Exception:
                                pass
                        self._notify_activity("streaming")
                        if self.on_progress is not None:
                            with contextlib.suppress(Exception):
                                self.on_progress(delta)
                elif event == "result":
                    result = obj.get("result") if isinstance(obj.get("result"), dict) else obj
                    status = str(result.get("status") or "").strip().upper()
                    meta_blob = json.dumps(
                        {k: v for k, v in result.items() if k not in ("response", "text")},
                        ensure_ascii=False,
                    )
                    if self._is_quota_text(meta_blob) or self._is_quota_text(status):
                        raise _WarmSessionFailure("warm_result_429_quota")
                    if status and status not in ("SUCCESS", "DONE", "OK"):
                        raise _WarmSessionFailure(f"warm_result_status_{status}")
                    response_text = (
                        result.get("response")
                        if isinstance(result.get("response"), str)
                        else "".join(deltas)
                    )
                    rcid = result.get("conversation_id")
                    if isinstance(rcid, str) and rcid:
                        conversation_id = rcid
                    self.conversation_id = conversation_id
                    return result, response_text
        finally:
            with self._state_lock:
                self._active_turn = False

    def run_turn(
        self,
        prompt: str,
        *,
        role: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        json_schema: dict | str | None = None,
        timeout: int | float | str | None = None,
        idle_timeout: int | float | None = None,
        on_progress: Callable[[str], None] | None = None,
        on_activity: Callable[..., None] | None = None,
        print_progress: bool | None = None,
        heartbeat_sec: float | None = None,
        allow_fallback: bool = True,
    ) -> AgyRunResult:
        safe_prompt = _reject_slash_command_text(prompt)
        if role is not None:
            self.role = str(role)
        if model is not None:
            self.model = model
        if effort is not None:
            self.effort = effort
        if mode is not None:
            self.mode = str(mode)
        if json_schema is not None:
            self.json_schema = json_schema
        if timeout is not None:
            self.timeout = timeout
        if idle_timeout is not None:
            self.idle_timeout = idle_timeout
        if on_progress is not None:
            self.on_progress = on_progress
        if on_activity is not None:
            self.on_activity = on_activity
        if print_progress is not None:
            self.print_progress = print_progress
        if heartbeat_sec is not None:
            self.heartbeat_sec = float(heartbeat_sec or 0.0)
        if self.mode not in ALLOWED_MODES:
            raise ValueError(f"Unsupported mode {self.mode!r}; expected one of {ALLOWED_MODES}")
        timeout_seconds = _parse_timeout_seconds(self.timeout)
        idle_timeout_sec = max(0.0, float(self.idle_timeout if self.idle_timeout is not None else 300))
        started = time.monotonic()
        max_reconnect_attempts = max(0, self.connect_retries)
        for attempt in range(max_reconnect_attempts + 1):
            try:
                self._ensure_session()
                prompt_to_send = self._pending_prefix + safe_prompt if self._pending_prefix else safe_prompt
                self._pending_prefix = ""
                frame = json.dumps(
                    {"event": "user", "message": {"content": prompt_to_send}},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                proc = self._proc
                if proc is None or proc.stdin is None:
                    raise _WarmSessionFailure("warm_stdin_unavailable")
                try:
                    proc.stdin.write(frame + "\n")
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError) as exc:
                    raise _WarmSessionFailure(f"warm_broken_pipe: {type(exc).__name__}") from exc
                sent_at = time.monotonic()
                result, response_text = self._await_result(timeout_seconds, idle_timeout_sec)
                elapsed_sec = round(time.monotonic() - sent_at, 3)
                delta = protocol.compute_turn_delta(self.prev_result, result)
                self.prev_result = result
                delta_usage = delta.get("usage") if isinstance(delta.get("usage"), dict) else {}
                fresh_in = int(delta_usage.get("fresh_in", delta_usage.get("input_tokens", 0)) or 0)
                cache_read = int(delta_usage.get("cache_read", delta_usage.get("cache_read_tokens", 0)) or 0)
                output_tokens = int(
                    delta_usage.get(
                        "output",
                        delta_usage.get("output_tokens", 0),
                    )
                    or 0
                )
                calls = int(delta_usage.get("calls", delta.get("num_turns", 0)) or 0)
                if calls <= 0 and (fresh_in or cache_read or output_tokens):
                    calls = 1
                usage = _empty_usage("stream_json_result_delta")
                usage["calls"] = calls
                usage["fresh_in"] = fresh_in
                usage["cache_read"] = cache_read
                usage["output_tokens"] = output_tokens
                usage["thinking_tokens"] = _to_nonneg_int(delta_usage.get("thinking_tokens"))
                usage["cache_hit_ratio"] = _compute_cache_hit_ratio(fresh_in, cache_read)
                usage["elapsed_sec"] = elapsed_sec
                usage["duration_sec"] = elapsed_sec
                usage["num_turns_delta"] = delta.get("num_turns", 0)
                usage["session_mode"] = "stream_json"
                usage["state_source"] = "warm_stream_json"
                usage["fallback_reason"] = ""
                usage["role"] = self.role
                usage["model"] = self.model or ""
                usage["effort"] = self.effort or ""
                usage["usage_source"] = "stream_json_result_delta"
                self.turns_completed += 1
                self.context_tokens += fresh_in + cache_read
                self._last_used_at = time.monotonic()
                self.last_state_source = "warm_stream_json"
                self.last_fallback_reason = ""
                return AgyRunResult((0, response_text, self.conversation_id, ""), usage=usage)
            except Exception as exc:
                if isinstance(exc, ValueError):
                    raise
                reason = str(exc) if isinstance(exc, _WarmSessionFailure) else f"{type(exc).__name__}: {exc}"
                quota_like = self._is_quota_text(reason) or self._stderr_indicates_quota()
                saved_cid = self.conversation_id
                self.last_fallback_reason = reason
                self.close()
                if quota_like:
                    # 429 / rate-limit / quota exhaustion: never retry through legacy -p.
                    self.last_state_source = "warm_stream_json_rate_limited"
                    self.rate_limit_skip_count += 1
                    usage = _empty_usage("none")
                    usage["session_mode"] = "stream_json"
                    usage["state_source"] = "warm_stream_json_rate_limited"
                    usage["fallback_reason"] = reason
                    usage["fallback_skipped_reason"] = "429_quota_no_legacy_retry"
                    usage["elapsed_sec"] = round(time.monotonic() - started, 3)
                    usage["role"] = self.role
                    usage["model"] = self.model or ""
                    usage["effort"] = self.effort or ""
                    raw_error = f"warm_429_quota: {reason}; legacy fallback skipped"
                    return AgyRunResult((429, "", saved_cid, raw_error), usage=usage)
                is_transient_disconnect = any(
                    reason.startswith(prefix)
                    for prefix in (
                        "warm_broken_pipe",
                        "warm_process_exit_",
                        "warm_stdin_unavailable",
                        "warm_spawn_failed",
                    )
                )
                if is_transient_disconnect and attempt < max_reconnect_attempts:
                    self.reconnect_count += 1
                    if self.connect_backoff_sec > 0:
                        delay = min(
                            self.connect_backoff_max_sec,
                            self.connect_backoff_sec * (2 ** attempt),
                        )
                        time.sleep(delay)
                    continue
                self.last_state_source = "legacy_fallback"
                self.fallback_count += 1
                if not allow_fallback:
                    raise _WarmSessionFailure(reason) from exc
                fb = run_agy(
                    prompt,
                    cwd=self.cwd,
                    mode=self.mode,
                    model=self.model,
                    effort=self.effort,
                    json_schema=self.json_schema,
                    timeout=self.timeout,
                    idle_timeout=self.idle_timeout,
                    stream=True,
                    agy_bin=self.agy_bin,
                    on_progress=self.on_progress,
                    on_activity=self.on_activity,
                    print_progress=self.print_progress,
                    heartbeat_sec=self.heartbeat_sec,
                )
                usage = dict(getattr(fb, "usage", None) or _empty_usage("none"))
                usage["session_mode"] = "stream_json"
                usage["state_source"] = "legacy_fallback"
                usage["fallback_reason"] = reason
                usage["elapsed_sec"] = round(time.monotonic() - started, 3)
                return AgyRunResult(tuple(fb), usage=usage)
        raise _WarmSessionFailure(self.last_fallback_reason or "warm_retry_exhausted")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a single agy -p turn using verified schema.")
    parser.add_argument("--prompt", required=True, help="Prompt text to send to agy.")
    parser.add_argument("--cwd", default=None, help="Working directory for agy.")
    parser.add_argument("--mode", default="plan", choices=ALLOWED_MODES, help="Execution mode.")
    parser.add_argument("--model", default=None, help="Optional model override.")
    parser.add_argument("--effort", default=None, help="Optional effort override.")
    parser.add_argument("--resume", default=None, help="Optional conversation_id to resume.")
    parser.add_argument("--timeout", default=0, help="Hard timeout in seconds or Go duration (0 = unlimited).")
    parser.add_argument("--idle-timeout", type=float, default=300, help="Idle stall timeout in seconds (0 = disabled).")
    parser.add_argument("--no-stream", action="store_true", help="Use json output instead of stream-json.")
    args = parser.parse_args()

    exit_code, text, conversation_id, raw_error = run_agy(
        args.prompt,
        cwd=args.cwd,
        mode=args.mode,
        model=args.model,
        effort=args.effort,
        resume=args.resume,
        timeout=args.timeout,
        idle_timeout=args.idle_timeout,
        stream=not args.no_stream,
        print_progress=False,
    )
    summary = {
        "exit_code": exit_code,
        "text": text,
        "conversation_id": conversation_id,
        "raw_error": raw_error,
    }
    print(json.dumps(summary, ensure_ascii=False))
    if exit_code == 0 and text.strip() and conversation_id:
        return 0
    return exit_code if exit_code != 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
