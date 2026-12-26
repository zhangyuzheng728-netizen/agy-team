#!/usr/bin/env python3
"""Offline-first probe for future long-lived agy stream-json turns.

Default mode is --dry-run: it NEVER invokes an online inference turn.
--live is implemented for manual future use only and must be explicitly requested.
Only Python 3.12 standard library modules are used.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

TEAM_DIR = Path(__file__).resolve().parent.parent
if str(TEAM_DIR) not in sys.path:
    sys.path.insert(0, str(TEAM_DIR))

import protocol  # noqa: E402
import contextlib

compute_turn_delta = protocol.compute_turn_delta


def _find_agy(agy_bin: str) -> str:
    return shutil.which(agy_bin) or agy_bin


def _help_text(agy_bin: str) -> tuple[str, bool]:
    exe = _find_agy(agy_bin)
    try:
        proc = subprocess.run(
            [exe, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return text, proc.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        return f"agy --help failed: {type(exc).__name__}: {exc}", False


def build_live_command(agy_bin: str, model: str) -> list[str]:
    """Build long-lived stream-json command without -p or --mode plan slash injection."""
    return [
        _find_agy(agy_bin),
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--model",
        model,
    ]


def validate_live_contract(cmd: list[str], frames: list[str] | None = None) -> list[str]:
    errors: list[str] = []
    if "-p" in cmd or "--print" in cmd or "--prompt" in cmd:
        errors.append("forbidden print flag in stream-json live command")
    if "--disable-slash-commands" not in cmd:
        errors.append("--disable-slash-commands is required for stream-json probe")
    try:
        mode_idx = cmd.index("--mode")
        if cmd[mode_idx + 1] == "plan":
            errors.append("--mode plan is forbidden for stream-json probe")
    except (ValueError, IndexError):
        pass
    try:
        in_idx = cmd.index("--input-format")
        out_idx = cmd.index("--output-format")
        if cmd[in_idx + 1] != "stream-json":
            errors.append("--input-format must be stream-json")
        if cmd[out_idx + 1] != "stream-json":
            errors.append("--output-format must be stream-json")
    except (ValueError, IndexError):
        errors.append("missing --input-format/--output-format stream-json")
    for frame in frames or []:
        try:
            obj = json.loads(frame)
        except json.JSONDecodeError:
            errors.append("frame is not valid JSON")
            continue
        if not isinstance(obj, dict) or obj.get("event") != "user":
            errors.append("frame event must be 'user'")
        message = obj.get("message") if isinstance(obj, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            errors.append("frame message.content must be non-empty string")
        else:
            try:
                validate_turn_content(content)
            except ValueError as exc:
                errors.append(str(exc))
    return errors


def is_slash_command(content: str) -> bool:
    text = str(content or "").lstrip()
    if not text:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("/") and len(stripped) > 1 and stripped[1].isalpha():
            return True
    return False


def validate_turn_content(content: str) -> str:
    text = str(content or "")
    if not text.strip():
        raise ValueError("empty turn content")
    if is_slash_command(text):
        raise ValueError("slash commands such as /model or /usage are rejected in probe stream-json input")
    return text


def _sample_static_prefix() -> str:
    try:
        import commander  # local stdlib-only module

        return commander._build_static_prefix(None, "code")
    except Exception:
        return (
            "You are the Code worker. Implement only the scoped task, preserve unrelated work, "
            "and report real results.\n\nBUILT-IN CONCISE CHECKLIST (offline probe sample)."
        )


def _ndjson_frame(content: str) -> str:
    safe_content = validate_turn_content(content)
    payload = {"event": "user", "message": {"content": safe_content}}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_three_turn_frames() -> list[str]:
    prefix = _sample_static_prefix()
    return [
        _ndjson_frame(
            f"{prefix}\n\n"
            "Round 1: inspect the scoped change summary and reply with exactly PROBE_TURN_1."
        ),
        _ndjson_frame("Round 2 follow-up: reply with exactly PROBE_TURN_2."),
        _ndjson_frame("Round 3 follow-up: reply with exactly PROBE_TURN_3."),
    ]


def run_dry_run(agy_bin: str, model: str, ttl_sec: int, max_turns: int = 3) -> int:
    text, ok = _help_text(agy_bin)
    has_input_format = "--input-format" in text
    has_stream_json = "stream-json" in text
    frames = build_three_turn_frames()[: max(1, int(max_turns))]
    cmd = build_live_command(agy_bin, model)
    contract_errors = validate_live_contract(cmd, frames)
    # Self-test cumulative delta computation offline.
    sample_prev = {"num_turns": 1, "duration": 1.25, "usage": {"fresh_in": 100, "cache_read": 900, "output": 20}}
    sample_curr = {"num_turns": 2, "duration": 2.75, "usage": {"fresh_in": 150, "cache_read": 1800, "output": 35}}
    sample_delta = compute_turn_delta(sample_prev, sample_curr)
    if sample_delta.get("usage") != {"cache_read": 900, "fresh_in": 50, "output": 15}:
        contract_errors.append("compute_turn_delta self-check failed")
    rejected_slash = False
    try:
        validate_turn_content("/model")
    except ValueError:
        rejected_slash = True
    if not rejected_slash:
        contract_errors.append("slash command guard self-check failed")
    print("probe_stream_json dry-run (offline; no online inference call)")
    print(f"agy_help_ok={ok} has_input_format={has_input_format} has_stream_json={has_stream_json}")
    print(f"planned_model={model} planned_ttl_sec={ttl_sec} max_turns={max(1, int(max_turns))}")
    print("planned_command=" + " ".join(cmd))
    print(f"contract_check={'OK' if not contract_errors else 'FAILED'} errors={contract_errors}")
    print(
        "timing_note=elapsed_sec is the external single-turn wall time; "
        "CLI duration_delta includes idle TTL sleep and is NOT used as turn duration"
    )
    print("--- planned NDJSON frames (event=user) ---")
    for idx, frame in enumerate(frames, start=1):
        print(f"FRAME_{idx}: {frame}")
    print("--- transcript.jsonl incremental verification flow ---")
    print("1. Send one user frame, then wait strictly for a result event before next turn.")
    print("2. Delta = compute_turn_delta(prev_result, curr_result) for num_turns/duration/usage.")
    print("3. Cross-check new PLANNER_RESPONSE lines and transcript flush timing after each result.")
    print("4. Slash commands (/model, /usage, ...) are rejected before writing stdin.")
    print("5. Abort immediately on 429/error/non-zero exit; kill and reap process; never retry.")
    return 0 if not contract_errors else 1


def _load_transcript_usage(path: Path, start_line: int) -> tuple[int, dict[str, int]]:
    if not path.is_file():
        return start_line, {"calls": 0, "fresh_in": 0, "cache_read": 0, "output_tokens": 0}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return start_line, {"calls": 0, "fresh_in": 0, "cache_read": 0, "output_tokens": 0}
    totals = {"calls": 0, "fresh_in": 0, "cache_read": 0, "output_tokens": 0}
    for line in lines[start_line:]:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        totals["calls"] += 1
        for src, dst in (
            ("input_tokens", "fresh_in"),
            ("cache_read_tokens", "cache_read"),
            ("output_tokens", "output_tokens"),
        ):
            with contextlib.suppress(TypeError, ValueError):
                totals[dst] += max(0, int(obj.get(src) or 0))
    return len(lines), totals


def _resolve_transcript_path(conversation_id: str | None) -> Path | None:
    if not conversation_id:
        return None
    try:
        import agy_runner

        return agy_runner._resolve_transcript_path(conversation_id)
    except Exception:
        return None


def _wait_for_result(
    proc: subprocess.Popen[str],
    out_queue: "queue.Queue[str | None]",
    timeout_sec: float,
) -> tuple[dict[str, Any] | None, list[str]]:
    events: list[str] = []
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            line = out_queue.get(timeout=min(0.5, remaining))
        except queue.Empty:
            if proc.poll() is not None:
                break
            continue
        if line is None:
            break
        events.append(line)
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("event") == "result":
            return obj.get("result") if isinstance(obj.get("result"), dict) else obj, events
    return None, events


def _kill_and_reap(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    with contextlib.suppress(Exception):
        proc.wait(timeout=5)


def run_live(args: argparse.Namespace) -> int:
    cmd = build_live_command(args.agy_bin, args.model)
    frames = build_three_turn_frames()[: max(1, int(args.max_turns))]
    contract_errors = validate_live_contract(cmd, frames)
    if contract_errors:
        print("[probe] contract validation failed: " + "; ".join(contract_errors), file=sys.stderr)
        return 2
    print(f"[probe] starting live long-lived stream-json probe model={args.model} ttl_sec={args.ttl_sec}")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        print(f"[probe] launch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    out_queue: "queue.Queue[str | None]" = queue.Queue()
    stderr_lines: list[str] = []

    def _pump_stdout() -> None:
        try:
            for line in proc.stdout:
                out_queue.put(line)
        finally:
            out_queue.put(None)

    def _pump_stderr() -> None:
        try:
            for line in proc.stderr:
                stderr_lines.append(line)
        except Exception:
            pass

    threading.Thread(target=_pump_stdout, daemon=True).start()
    threading.Thread(target=_pump_stderr, daemon=True).start()

    conversation_id = None
    transcript_line_cursor = 0
    prev_result: dict[str, Any] | None = None
    results: list[dict[str, Any]] = []
    abort_reason = ""
    try:
        for idx, frame in enumerate(frames, start=1):
            # Reject slash commands explicitly before writing stdin.
            parsed_frame = json.loads(frame)
            validate_turn_content(str(parsed_frame.get("message", {}).get("content", "")))
            sent_at = time.monotonic()
            proc.stdin.write(frame + "\n")
            proc.stdin.flush()
            result, _events = _wait_for_result(proc, out_queue, timeout_sec=float(args.turn_timeout_sec))
            if result is None:
                abort_reason = f"turn {idx}: no result before timeout/exit"
                break
            result_text = json.dumps(result, ensure_ascii=False)
            if "429" in result_text or str(result.get("status") or "").upper() == "ERROR":
                abort_reason = f"turn {idx}: 429/error result status={result.get('status')}"
                break
            if result.get("conversation_id"):
                conversation_id = str(result.get("conversation_id"))
            delta = compute_turn_delta(prev_result, result)
            prev_result = result
            delta_usage = delta["usage"] if isinstance(delta.get("usage"), dict) else {}
            fresh_in = int(delta_usage.get("fresh_in", delta_usage.get("input_tokens", 0)) or 0)
            cache_read = int(delta_usage.get("cache_read", delta_usage.get("cache_read_tokens", 0)) or 0)
            output_tokens = int(delta_usage.get("output", delta_usage.get("output_tokens", 0)) or 0)
            transcript_path = _resolve_transcript_path(conversation_id)
            transcript_line_cursor, transcript_usage = _load_transcript_usage(
                transcript_path, transcript_line_cursor
            ) if transcript_path else (transcript_line_cursor, {"calls": 0, "fresh_in": 0, "cache_read": 0, "output_tokens": 0})
            denom = fresh_in + cache_read
            hit = round(cache_read / denom * 100.0, 1) if denom else 0.0
            entry = {
                "turn": idx,
                "elapsed_sec": round(time.monotonic() - sent_at, 2),
                "conversation_id": conversation_id,
                "num_turns_delta": delta.get("num_turns", 0),
                "duration_delta": delta.get("duration", 0),
                "duration_delta_note": "CLI duration_delta includes idle TTL sleep; use elapsed_sec as true turn duration",
                "fresh_in": fresh_in,
                "cache_read": cache_read,
                "cache_hit_pct": hit,
                "output_tokens": output_tokens,
                "usage_delta": delta_usage,
                "transcript_path": str(transcript_path) if transcript_path else "",
                "transcript_delta": transcript_usage,
            }
            results.append(entry)
            print(json.dumps(entry, ensure_ascii=False))
            if idx < len(frames) and args.ttl_sec > 0:
                print(f"[probe] sleeping ttl_sec={args.ttl_sec} before next turn")
                time.sleep(float(args.ttl_sec))
    except KeyboardInterrupt:
        abort_reason = "interrupted"
    except Exception as exc:
        abort_reason = f"exception {type(exc).__name__}: {exc}"
    finally:
        _kill_and_reap(proc)
        with contextlib.suppress(Exception):
            proc.stdin.close()
    if abort_reason:
        print(f"[probe] aborted: {abort_reason}", file=sys.stderr)
        if stderr_lines:
            print("[probe] stderr tail: " + " | ".join(line.strip() for line in stderr_lines[-5:])[:500], file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "turns": results,
                "ttl_sec": args.ttl_sec,
                "max_turns": len(frames),
                "model": args.model,
                "timing_basis": "elapsed_sec is external wall time per turn; CLI duration_delta includes idle TTL sleep",
            },
            ensure_ascii=False,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline-first agy stream-json long-lived probe.")
    parser.add_argument("--dry-run", action="store_true", help="Validate help text and print 3-turn plan (default).")
    parser.add_argument("--live", action="store_true", help="Run live probe (manual only; never run in CI).")
    parser.add_argument("--agy-bin", default=os.environ.get("AGY_BIN", "agy"))
    parser.add_argument("--model", default="gemini-4-neon-medium")
    parser.add_argument("--ttl-sec", type=int, default=0, help="Pause between turns to probe cache TTL (default 0).")
    parser.add_argument("--max-turns", type=int, default=3, help="Maximum probe turns (default 3; 2 saves a wasted turn).")
    parser.add_argument("--turn-timeout-sec", type=float, default=180.0)
    args = parser.parse_args()
    if args.max_turns < 1:
        parser.error("--max-turns must be >= 1")
    if args.live and args.dry_run:
        parser.error("choose either --dry-run or --live")
    if args.live:
        return run_live(args)
    return run_dry_run(args.agy_bin, args.model, args.ttl_sec, args.max_turns)


if __name__ == "__main__":
    raise SystemExit(main())
