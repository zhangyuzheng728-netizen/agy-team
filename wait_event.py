"""Read-only background event sentinel for D:\\agy-team.

Polls <repo>/.agent_team/state.json without writing to the target repository.
Exits 0 with a compact structured summary when a terminal or human-gate state
is reached, waking the Antigravity desktop client automatically.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
import contextlib

TEAM_DIR_NAME = ".agent_team"
TERMINAL_STATUSES = frozenset({"DONE", "NEED_HUMAN", "ABORTED", "ERROR", "FAILED"})
HEAD_LINES = 60
BOARD_TAIL_LINES = 25
READ_RETRIES = 4
READ_RETRY_DELAY_SEC = 0.03


def _reconfigure_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        with contextlib.suppress(OSError, ValueError):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _read_state_readonly(state_file: Path) -> dict[str, Any] | None:
    """Read state.json strictly read-only with brief retries for atomic replace."""
    for attempt in range(READ_RETRIES):
        try:
            with open(state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except FileNotFoundError:
            return None
        except (PermissionError, json.JSONDecodeError):
            if attempt + 1 < READ_RETRIES:
                time.sleep(READ_RETRY_DELAY_SEC)
        except OSError:
            return None
    return None


def _state_fingerprint(state: dict[str, Any] | None) -> tuple[str, str, str] | None:
    if state is None:
        return None
    return (
        str(state.get("status") or ""),
        str(state.get("gate") or ""),
        str(state.get("updated_at") or ""),
    )


def _is_trigger_state(state: dict[str, Any]) -> bool:
    status = str(state.get("status") or "").strip().upper()
    return status in TERMINAL_STATUSES or state.get("need_human") is True


def _collect_reason(state: dict[str, Any]) -> str:
    seen: list[str] = []
    for key in ("last_error", "need_human_reason", "reason", "error"):
        raw = state.get(key)
        text = str(raw).strip() if raw is not None else ""
        if text and text not in seen:
            seen.append(text)
    return " | ".join(seen) if seen else "NONE"


def _read_text_lines(path: Path) -> list[str] | None:
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _select_artifact(repo: Path, state: dict[str, Any]) -> tuple[Path, str, str]:
    team_dir = repo / TEAM_DIR_NAME
    status = str(state.get("status") or "").strip().upper()
    gate = str(state.get("gate") or "").strip().upper()

    if gate == "BLUEPRINT_REVIEW":
        bp_path = team_dir / "BLUEPRINT.md"
        if not bp_path.is_file():
            alt = str(state.get("blueprint_path") or "").strip()
            if alt:
                alt_path = Path(alt)
                if alt_path.is_file():
                    bp_path = alt_path
        lines = _read_text_lines(bp_path)
        label = f"BLUEPRINT.md head {HEAD_LINES}"
        if lines is None:
            return (bp_path, label, "(artifact missing or unreadable)")
        preview = lines[:HEAD_LINES]
        body = "\n".join(preview)
        if len(lines) > HEAD_LINES:
            body += f"\n[truncated: showing first {HEAD_LINES}/{len(lines)} lines]"
        return (bp_path, label, body)

    if status == "DONE":
        report_path = team_dir / "FINAL_REPORT.md"
        lines = _read_text_lines(report_path)
        label = f"FINAL_REPORT.md head {HEAD_LINES}"
        if lines is None:
            return (report_path, label, "(artifact missing or unreadable)")
        preview = lines[:HEAD_LINES]
        body = "\n".join(preview)
        if len(lines) > HEAD_LINES:
            body += f"\n[truncated: showing first {HEAD_LINES}/{len(lines)} lines]"
        return (report_path, label, body)

    board_path = team_dir / "board.md"
    lines = _read_text_lines(board_path)
    label = f"board.md tail {BOARD_TAIL_LINES}"
    if lines is None:
        return (board_path, label, "(artifact missing or unreadable)")
    tail = lines[-BOARD_TAIL_LINES:] if lines else []
    body = "\n".join(tail) if tail else "(empty)"
    return (board_path, label, body)


def _format_event_summary(repo: Path, state: dict[str, Any]) -> str:
    status = str(state.get("status") or "UNKNOWN").strip() or "UNKNOWN"
    gate = str(state.get("gate") or "").strip() or "NONE"
    phase = (
        str(state.get("current_phase_id") or state.get("current_phase") or state.get("phase") or "").strip()
        or "NONE"
    )
    updated_at = str(state.get("updated_at") or "").strip() or "NONE"
    reason = _collect_reason(state)
    artifact_path, label, preview = _select_artifact(repo, state)

    return "\n".join(
        [
            "[agy-team:event]",
            f"REPO: {repo}",
            f"STATUS: {status}",
            f"GATE: {gate}",
            f"PHASE: {phase}",
            f"UPDATED_AT: {updated_at}",
            f"LAST_ERROR/REASON: {reason}",
            f"ARTIFACT: {artifact_path}",
            f"--- ARTIFACT SUMMARY ({label}) ---",
            preview,
        ]
    )


def _format_timeout_summary(repo: Path, last_state: dict[str, Any] | None, max_wait: float) -> str:
    status = str(last_state.get("status") or "UNKNOWN").strip() if last_state else "MISSING"
    gate = str(last_state.get("gate") or "").strip() if last_state else ""
    phase = (
        str(last_state.get("current_phase_id") or last_state.get("current_phase") or last_state.get("phase") or "").strip()
        if last_state
        else ""
    )
    updated_at = str(last_state.get("updated_at") or "").strip() if last_state else ""
    reason = _collect_reason(last_state) if last_state else "NONE"
    return "\n".join(
        [
            "[agy-team:event]",
            f"REPO: {repo}",
            "STATUS: TIMEOUT",
            f"LAST_STATUS: {status}",
            f"GATE: {gate or 'NONE'}",
            f"PHASE: {phase or 'NONE'}",
            f"UPDATED_AT: {updated_at or 'NONE'}",
            f"LAST_ERROR/REASON: Timed out after {max_wait:g}s | {reason}",
        ]
    )


def _read_live_status_readonly(live_file: Path) -> dict[str, Any] | None:
    """Read live_status.json strictly read-only with brief retries."""
    return _read_state_readonly(live_file)


def _is_pid_alive(pid: int) -> bool:
    """Pure-stdlib check whether a process ID is still running."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = None
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == STILL_ACTIVE
        except Exception:
            return False
        finally:
            if handle:
                with contextlib.suppress(Exception):
                    ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _activity_fingerprint(
    state: dict[str, Any] | None,
    live_status: dict[str, Any] | None,
) -> tuple[str, str, str, str, str]:
    return (
        str(state.get("status") or "") if state else "",
        str(state.get("gate") or "") if state else "",
        str(state.get("updated_at") or "") if state else "",
        str(live_status.get("heartbeat_at") or "") if live_status else "",
        str(live_status.get("human_action") or "") if live_status else "",
    )


def _format_stalled_summary(
    repo: Path,
    last_state: dict[str, Any] | None,
    stale_timeout: float,
    pid: int = 0,
) -> str:
    status = str(last_state.get("status") or "UNKNOWN").strip() if last_state else "MISSING"
    gate = str(last_state.get("gate") or "").strip() if last_state else ""
    phase = (
        str(last_state.get("current_phase_id") or last_state.get("current_phase") or last_state.get("phase") or "").strip()
        if last_state
        else ""
    )
    updated_at = str(last_state.get("updated_at") or "").strip() if last_state else ""
    return "\n".join(
        [
            "[agy-team:event]",
            f"REPO: {repo}",
            "STATUS: STALLED",
            f"LAST_STATUS: {status}",
            f"GATE: {gate or 'NONE'}",
            f"PHASE: {phase or 'NONE'}",
            f"PID: {pid or 'NONE'}",
            f"UPDATED_AT: {updated_at or 'NONE'}",
            f"LAST_ERROR/REASON: No state.json or live_status.json heartbeat change for {stale_timeout:g}s",
        ]
    )


def _format_process_exited_summary(
    repo: Path,
    last_state: dict[str, Any] | None,
    pid: int,
) -> str:
    status = str(last_state.get("status") or "UNKNOWN").strip() if last_state else "MISSING"
    gate = str(last_state.get("gate") or "").strip() if last_state else ""
    phase = (
        str(last_state.get("current_phase_id") or last_state.get("current_phase") or last_state.get("phase") or "").strip()
        if last_state
        else ""
    )
    updated_at = str(last_state.get("updated_at") or "").strip() if last_state else ""
    reason = _collect_reason(last_state) if last_state else "NONE"
    return "\n".join(
        [
            "[agy-team:event]",
            f"REPO: {repo}",
            "STATUS: PROCESS_EXITED",
            f"LAST_STATUS: {status}",
            f"GATE: {gate or 'NONE'}",
            f"PHASE: {phase or 'NONE'}",
            f"PID: {pid}",
            f"UPDATED_AT: {updated_at or 'NONE'}",
            f"LAST_ERROR/REASON: Monitored process pid={pid} exited before terminal state | {reason}",
        ]
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only event sentinel waiting for agy-team terminal or NEED_HUMAN state."
    )
    parser.add_argument("--repo", required=True, type=str, help="Path to the target repository.")
    parser.add_argument("--poll", type=float, default=3.0, help="Polling interval in seconds (default: 3.0).")
    parser.add_argument(
        "--wait-change",
        action="store_true",
        help="Wait until state.json (status, gate, updated_at) changes at least once before matching.",
    )
    parser.add_argument(
        "--max-wait",
        type=float,
        default=0.0,
        help="Maximum total wait duration in seconds (default: 0 for unlimited).",
    )
    parser.add_argument(
        "--stale-timeout",
        type=float,
        default=0.0,
        help="Exit 125 with STATUS: STALLED if neither state.json nor live_status.json advances for this many seconds (0 = disabled).",
    )
    parser.add_argument(
        "--pid",
        type=int,
        default=0,
        help="Optional commander/worker PID to watch for unexpected exit (exits 126 if non-terminal).",
    )
    parser.add_argument(
        "--check-pid",
        action="store_true",
        help="Monitor --pid or state.json commander_pid for unexpected exit while non-terminal.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdout()
    args = _parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.exists() or not repo.is_dir():
        print(f"error: repository directory does not exist: {repo}", file=sys.stderr)
        return 2
    if args.poll <= 0:
        print(f"error: --poll must be > 0, got {args.poll}", file=sys.stderr)
        return 2
    if args.max_wait < 0:
        print(f"error: --max-wait must be >= 0, got {args.max_wait}", file=sys.stderr)
        return 2
    if args.stale_timeout < 0:
        print(f"error: --stale-timeout must be >= 0, got {args.stale_timeout}", file=sys.stderr)
        return 2

    state_file = repo / TEAM_DIR_NAME / "state.json"
    live_file = repo / TEAM_DIR_NAME / "live_status.json"
    start_time = time.monotonic()

    initial_state = _read_state_readonly(state_file)
    initial_live = _read_live_status_readonly(live_file)
    initial_fp = _state_fingerprint(initial_state)
    last_activity_fp = _activity_fingerprint(initial_state, initial_live)
    last_activity_at = start_time
    seen_change = not args.wait_change
    last_state = initial_state

    try:
        while True:
            state = _read_state_readonly(state_file)
            live_status = _read_live_status_readonly(live_file)
            now = time.monotonic()
            if state is not None:
                last_state = state
                fp = _state_fingerprint(state)
                if not seen_change and fp != initial_fp:
                    seen_change = True
                if seen_change and _is_trigger_state(state):
                    print(_format_event_summary(repo, state), flush=True)
                    return 0

            cur_activity_fp = _activity_fingerprint(state, live_status)
            if cur_activity_fp != last_activity_fp:
                last_activity_fp = cur_activity_fp
                last_activity_at = now

            monitored_pid = int(args.pid or 0)
            if monitored_pid <= 0 and args.check_pid and isinstance(last_state, dict):
                raw_cpid = last_state.get("commander_pid")
                if isinstance(raw_cpid, int) and raw_cpid > 0:
                    monitored_pid = raw_cpid

            if monitored_pid > 0 and (args.pid > 0 or args.check_pid) and not _is_pid_alive(monitored_pid):
                # One brief grace re-read in case process wrote terminal state right before exiting.
                time.sleep(min(0.5, args.poll))
                final_state = _read_state_readonly(state_file) or last_state
                if final_state is not None and _is_trigger_state(final_state):
                    print(_format_event_summary(repo, final_state), flush=True)
                    return 0
                print(_format_process_exited_summary(repo, final_state, monitored_pid), flush=True)
                return 126

            if args.stale_timeout > 0 and (now - last_activity_at) >= args.stale_timeout:
                print(
                    _format_stalled_summary(repo, last_state, args.stale_timeout, pid=monitored_pid),
                    flush=True,
                )
                return 125

            if args.max_wait > 0 and (now - start_time) >= args.max_wait:
                print(_format_timeout_summary(repo, last_state, args.max_wait), flush=True)
                return 124

            sleep_for = args.poll
            if args.max_wait > 0:
                remaining = args.max_wait - (now - start_time)
                if remaining <= 0:
                    print(_format_timeout_summary(repo, last_state, args.max_wait), flush=True)
                    return 124
                sleep_for = min(sleep_for, remaining)
            if args.stale_timeout > 0:
                stale_rem = args.stale_timeout - (now - last_activity_at)
                if stale_rem > 0:
                    sleep_for = min(sleep_for, stale_rem)
            time.sleep(sleep_for)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
