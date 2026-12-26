"""Role-locked polling worker for D:\\agy-team."""

from __future__ import annotations

import argparse
import atexit
from collections import deque
import difflib
import importlib.util
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from agy_runner import WarmStreamSession, run_agy
import protocol
import contextlib

ROLE_MODE_LOCK = {
    "code": "accept-edits",
    "review": "plan",
}
ALLOWED_VERIFY_BINS = frozenset(
    {"python", "python3", "pytest", "ruff", "ty", "npm", "npx", "node", "vitest", "cargo", "go"}
)
_UNSAFE_SHELL_TOKENS = ("&&", "||", ";", "|", ">", "<", "$", "`", "\n", "\r")
VERIFY_CMD_TIMEOUT_SEC = 180
VERIFY_ERR_MAX_LINES = 40
VERIFY_ERR_MAX_CHARS = 2500
VERIFY_LOG_MAX_BYTES = 5 * 1024 * 1024
VERIFY_LOG_HEAD_LINES = 40
VERIFY_LOG_TAIL_LINES = 10
VERIFY_HEARTBEAT_INTERVAL_SEC = 20.0
VERIFY_SOURCE_CONTEXT_LINES = 25
VERIFY_SOURCE_MAX_BLOCKS = 3
VERIFY_SOURCE_MAX_BYTES = 2500
_VERIFY_FILE_LINE_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:[\\/]|/)?[^\s:'\"()<>|]+?\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|rb|php|cs|cpp|c|h|css|scss|html|json|yaml|yml|toml|md)):(?P<line>\d+)"
)
SNAPSHOT_IGNORE_DIRS = frozenset({".agent_team", ".git", "__pycache__", ".venv", "node_modules"})
SNAPSHOT_MAX_FILE_BYTES = 256 * 1024
DEFAULT_INLINE_DIFF_MAX_BYTES = 14000
INLINE_DIFF_HARD_CONSTRAINT = "已内联完整变更 diff，除非核对跨文件引用，否则严禁遍历无关目录。"


def _truncate_verify_error(
    text: str,
    max_lines: int = VERIFY_ERR_MAX_LINES,
    max_chars: int = VERIFY_ERR_MAX_CHARS,
) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    lines = raw.splitlines()
    omitted_lines = 0
    if max_lines > 0 and len(lines) > max_lines:
        omitted_lines = len(lines) - max_lines
        lines = lines[:max_lines]
    excerpt = "\n".join(lines)
    if max_chars > 0 and len(excerpt) > max_chars:
        cut = excerpt[:max_chars]
        kept = cut.count("\n") + (1 if cut and not cut.endswith("\n") else 0)
        omitted_lines += max(0, len(lines) - kept)
        excerpt = cut.rstrip()
    if omitted_lines > 0:
        excerpt = f"{excerpt}\n... (truncated: {omitted_lines} more line(s) omitted)"
    return excerpt


def _parse_and_validate_verify_cmd(raw_cmd: str) -> tuple[list[str] | None, str]:
    cmd = str(raw_cmd or "").strip()
    if not cmd:
        return (None, "empty command")
    for tok in _UNSAFE_SHELL_TOKENS:
        if tok in cmd:
            return (None, f"contains forbidden shell metacharacter {tok!r}")
    try:
        tokens = shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError as exc:
        return (None, f"parse error: {exc}")
    if os.name == "nt":
        cleaned: list[str] = []
        for t in tokens:
            if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "'" and t[-1] == "'")):
                cleaned.append(t[1:-1])
            else:
                cleaned.append(t)
        tokens = cleaned
    if not tokens:
        return (None, "empty parsed command")
    head = tokens[0]
    if "/" in head or "\\" in head:
        return (None, "executable must be a bare whitelisted command name")
    exe_key = head.lower()
    for ext in (".exe", ".cmd", ".bat"):
        if exe_key.endswith(ext):
            exe_key = exe_key[: -len(ext)]
            break
    if exe_key not in ALLOWED_VERIFY_BINS:
        return (None, f"executable {head!r} not in whitelist")
    return (tokens, exe_key)


def _build_verify_env_and_local_bins(repo: Path) -> tuple[dict[str, str], list[str], list[str]]:
    """Build subprocess env with repo-local toolchain bins prepended (never mutates global PATH)."""
    candidates = [
        repo / ".venv" / "Scripts",
        repo / ".venv" / "bin",
        repo / "venv" / "Scripts",
        repo / "venv" / "bin",
        repo / "backend" / ".venv" / "Scripts",
        repo / "backend" / ".venv" / "bin",
        repo / ".tools" / "bin",
        repo / "node_modules" / ".bin",
        repo / "frontend" / "node_modules" / ".bin",
    ]
    existing_bins = [str(p) for p in candidates if p.is_dir()]
    probed_list = [str(p) for p in candidates]
    sub_env = os.environ.copy()
    if existing_bins:
        cur_path = sub_env.get("PATH", "")
        sub_env["PATH"] = os.pathsep.join([*existing_bins, cur_path]) if cur_path else os.pathsep.join(existing_bins)
    venv_dir = repo / ".venv"
    if venv_dir.is_dir():
        sub_env["VIRTUAL_ENV"] = str(venv_dir)
    return (sub_env, existing_bins, probed_list)


def _safe_run_component(value: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "").strip())
    return cleaned or "verify"


def _write_plain_verify_log(repo: Path, run_id: str, idx: int, text: str) -> tuple[str, int]:
    log_dir = protocol.logs_dir(repo)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = (log_dir / f"{_safe_run_component(run_id)}_{idx}.log").resolve()
    with contextlib.suppress(OSError):
        log_path.write_text(text + ("\n" if text and not text.endswith("\n") else ""), encoding="utf-8")
    return str(log_path), (len(text.splitlines()) if text else 0)


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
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


def _extract_source_slices(repo: Path, output_text: str) -> str:
    """Safely extract at most 3 in-repo file:line slices within 2.5 KB total."""
    try:
        repo_root = Path(repo).resolve()
        blocks: list[str] = []
        seen: set[tuple[str, int]] = set()
        used_bytes = 0
        for match in _VERIFY_FILE_LINE_RE.finditer(output_text or ""):
            if len(blocks) >= VERIFY_SOURCE_MAX_BLOCKS:
                break
            raw_path = match.group("path")
            try:
                line_no = int(match.group("line"))
            except ValueError:
                continue
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = repo_root / candidate
            try:
                resolved = candidate.resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                continue
            try:
                if not resolved.is_relative_to(repo_root) or not resolved.is_file():
                    continue
            except (OSError, ValueError):
                continue
            key = (str(resolved), line_no)
            if key in seen:
                continue
            seen.add(key)
            try:
                lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            if line_no < 1 or line_no > len(lines):
                continue
            start = max(0, line_no - 1 - VERIFY_SOURCE_CONTEXT_LINES)
            end = min(len(lines), line_no + VERIFY_SOURCE_CONTEXT_LINES)
            rel = resolved.relative_to(repo_root).as_posix()
            header = f"[{rel}:{line_no}]"
            body = "\n".join(f"{i + 1}: {lines[i]}" for i in range(start, end))
            block = header + "\n" + body
            block_bytes = len(block.encode("utf-8", errors="replace"))
            remaining = VERIFY_SOURCE_MAX_BYTES - used_bytes
            if remaining <= 0:
                break
            if block_bytes > remaining:
                block = block.encode("utf-8", errors="replace")[: max(0, remaining - 3)].decode(
                    "utf-8", errors="ignore"
                )
                if not block:
                    break
                block += "..."
                block_bytes = len(block.encode("utf-8", errors="replace"))
            blocks.append(block)
            used_bytes += block_bytes
        return "\n---\n".join(blocks)
    except Exception:
        return ""


def _format_head_excerpt(head_lines: list[str], total_lines: int, log_path: str) -> str:
    kept = head_lines[:VERIFY_LOG_HEAD_LINES]
    text = "\n".join(kept)
    if len(text) > 2200:
        text = text[:2200].rstrip()
    omitted = max(0, total_lines - len(kept))
    if omitted > 0:
        text = f"{text}\n... (truncated: {omitted} line(s) omitted; full log: {log_path})"
    return text


def run_safe_verify_cmds(
    repo: Path,
    verify_cmds: list[str],
    *,
    timeout_sec: int = VERIFY_CMD_TIMEOUT_SEC,
    run_id: str | None = None,
    heartbeat_interval_sec: float = VERIFY_HEARTBEAT_INTERVAL_SEC,
) -> dict[str, Any]:
    """Safely execute whitelisted single verify commands with shell=False, bounded streaming logs."""
    results: list[dict[str, Any]] = []
    ran_count = 0
    failed_count = 0
    not_found_count = 0
    skipped_unsafe_count = 0
    sub_env, existing_bins, _probed_list = _build_verify_env_and_local_bins(repo)
    local_bin_path = os.pathsep.join(existing_bins)
    effective_run_id = _safe_run_component(run_id or "verify")

    for idx, raw in enumerate(verify_cmds, start=1):
        raw_str = str(raw or "").strip()
        tokens, info = _parse_and_validate_verify_cmd(raw_str)
        if tokens is None:
            skipped_unsafe_count += 1
            log_path, total_lines = _write_plain_verify_log(
                repo, effective_run_id, idx, f"skipped_unsafe: {info}"
            )
            results.append(
                {
                    "cmd": raw_str,
                    "status": "skipped_unsafe",
                    "exit_code": None,
                    "duration_sec": 0.0,
                    "error_excerpt": "",
                    "reason": info,
                    "log_path": log_path,
                    "total_lines": total_lines,
                    "truncated": False,
                    "head_excerpt": f"skipped_unsafe: {info}",
                    "tail_excerpt": f"skipped_unsafe: {info}",
                }
            )
            continue

        exe_key = info
        if exe_key in ("python", "python3"):
            local_py = shutil.which(tokens[0], path=local_bin_path) if local_bin_path else None
            resolved = local_py or sys.executable
        else:
            resolved = shutil.which(tokens[0], path=sub_env.get("PATH", ""))
        if not resolved:
            ran_count += 1
            failed_count += 1
            not_found_count += 1
            probed_desc = ", ".join(existing_bins) if existing_bins else "none"
            reason_text = (
                f"Executable not found: {tokens[0]} "
                f"(probed local: {probed_desc}; "
                "candidates: .venv/Scripts, venv/Scripts, backend/.venv/Scripts, "
                ".tools/bin, node_modules/.bin, frontend/node_modules/.bin + PATH)"
            )
            log_path, total_lines = _write_plain_verify_log(repo, effective_run_id, idx, reason_text)
            results.append(
                {
                    "cmd": raw_str,
                    "status": "not_found",
                    "exit_code": 127,
                    "duration_sec": 0.0,
                    "probed_paths": existing_bins,
                    "error_excerpt": reason_text,
                    "log_path": log_path,
                    "total_lines": total_lines,
                    "truncated": False,
                    "head_excerpt": reason_text,
                    "tail_excerpt": reason_text,
                }
            )
            continue

        log_dir = protocol.logs_dir(repo)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = (log_dir / f"{effective_run_id}_{idx}.log").resolve()
        cmd_head = protocol.sanitize_detail_target(tokens[0], kind="command") or tokens[0]
        start_ts = time.monotonic()
        head_lines: list[str] = []
        tail_lines: deque[str] = deque(maxlen=VERIFY_LOG_TAIL_LINES)
        log_lock = threading.Lock()
        state = {"total_lines": 0, "bytes_written": 0, "truncated": False}
        log_file = None
        try:
            log_file = open(log_path, "w", encoding="utf-8", newline="\n", errors="replace")  # noqa: SIM115
        except OSError:
            log_file = None

        def _drain(stream) -> None:
            if stream is None:
                return
            try:
                for line in stream:
                    preview = line.rstrip("\n")
                    if len(preview) > 500:
                        preview = preview[:497] + "..."
                    with log_lock:
                        state["total_lines"] += 1
                        if len(head_lines) < VERIFY_LOG_HEAD_LINES:
                            head_lines.append(preview)
                        tail_lines.append(preview)
                        if log_file is not None and not state["truncated"]:
                            data = line.encode("utf-8", errors="replace")
                            if state["bytes_written"] + len(data) > VERIFY_LOG_MAX_BYTES:
                                marker = (
                                    "\n... [log truncated: exceeded 5 MB; command continues draining] ...\n"
                                )
                                try:
                                    log_file.write(marker)
                                    log_file.flush()
                                except Exception:
                                    pass
                                state["truncated"] = True
                            else:
                                try:
                                    log_file.write(line)
                                    state["bytes_written"] += len(data)
                                except Exception:
                                    pass
            except Exception:
                return

        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                [resolved, *tokens[1:]],
                cwd=str(repo),
                env=sub_env,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            duration = round(time.monotonic() - start_ts, 2)
            ran_count += 1
            failed_count += 1
            if log_file is not None:
                try:
                    log_file.write(str(exc) + "\n")
                    log_file.flush()
                except Exception:
                    pass
            log_path_s, total_lines = log_path, 1
            if log_file is not None:
                with contextlib.suppress(Exception):
                    log_file.close()
            results.append(
                {
                    "cmd": raw_str,
                    "status": "failed",
                    "exit_code": 127,
                    "duration_sec": duration,
                    "error_excerpt": _truncate_verify_error(str(exc)),
                    "log_path": log_path_s,
                    "total_lines": total_lines,
                    "truncated": False,
                    "head_excerpt": str(exc),
                    "tail_excerpt": str(exc),
                }
            )
            continue

        stdout_thread = threading.Thread(target=_drain, args=(proc.stdout,), daemon=True)
        stderr_thread = threading.Thread(target=_drain, args=(proc.stderr,), daemon=True)
        stdout_thread.start()
        stderr_thread.start()

        with contextlib.suppress(Exception):
            protocol.update_live_status(
                repo,
                state_source="orchestrator_inferred",
                human_action="正在运行本地测试门禁",
                detail_target=cmd_head,
                step_started_at=protocol.utc_now_iso(),
                step_elapsed_sec=0,
                event=f"verify start {cmd_head}",
            )

        timed_out = False
        last_heartbeat = time.monotonic()
        interval = max(0.1, float(heartbeat_interval_sec)) if heartbeat_interval_sec else 0.0
        while True:
            elapsed = time.monotonic() - start_ts
            if timeout_sec > 0 and elapsed >= timeout_sec:
                timed_out = True
                _terminate_process_tree(proc)
                break
            wait_slice = 0.2
            if timeout_sec > 0:
                wait_slice = min(wait_slice, max(0.01, timeout_sec - elapsed))
            if interval > 0:
                wait_slice = min(wait_slice, max(0.01, interval - (time.monotonic() - last_heartbeat)))
            try:
                proc.wait(timeout=wait_slice)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                if interval > 0 and now - last_heartbeat >= interval:
                    last_heartbeat = now
                    hb_elapsed = int(now - start_ts)
                    protocol.maybe_set_terminal_title(f"agy-team verify {cmd_head}")
                    print(
                        f"[worker:verify] 正在运行本地测试门禁 cmd={cmd_head} elapsed={hb_elapsed}s log={log_path.name}",
                        flush=True,
                    )
                    with contextlib.suppress(Exception):
                        protocol.update_live_status(
                            repo,
                            state_source="orchestrator_inferred",
                            human_action="正在运行本地测试门禁",
                            detail_target=cmd_head,
                            event=f"verify heartbeat elapsed={hb_elapsed}s",
                        )

        stdout_thread.join(timeout=5.0)
        stderr_thread.join(timeout=5.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()
        if log_file is not None:
            with log_lock:
                try:
                    log_file.flush()
                    os.fsync(log_file.fileno())
                except Exception:
                    pass
                with contextlib.suppress(Exception):
                    log_file.close()
        duration = round(time.monotonic() - start_ts, 2)
        ran_count += 1
        with log_lock:
            total_lines = state["total_lines"]
            truncated = bool(state["truncated"])
            head_copy = list(head_lines)
            tail_copy = list(tail_lines)
        if timed_out:
            failed_count += 1
            status = "timeout"
            exit_code = 124
        else:
            rc = proc.returncode if proc.returncode is not None else 124
            exit_code = int(rc)
            if exit_code == 0:
                status = "passed"
            else:
                failed_count += 1
                status = "failed"
        head_excerpt = _format_head_excerpt(head_copy, total_lines, str(log_path))
        tail_excerpt = "\n".join(tail_copy)
        error_excerpt = "" if status == "passed" else head_excerpt
        if status == "timeout":
            prefix = f"Command timed out after {timeout_sec}s.\n"
            error_excerpt = prefix + head_excerpt
        result_entry: dict[str, Any] = {
            "cmd": raw_str,
            "status": status,
            "exit_code": exit_code,
            "duration_sec": duration,
            "error_excerpt": error_excerpt,
            "log_path": str(log_path),
            "total_lines": total_lines,
            "truncated": truncated,
            "head_excerpt": "\n".join(head_copy),
            "tail_excerpt": tail_excerpt,
        }
        if status in ("failed", "timeout"):
            combined_for_slices = "\n".join([*head_copy, *tail_copy])
            slices = _extract_source_slices(repo, combined_for_slices)
            if slices:
                result_entry["source_slices"] = slices
        results.append(result_entry)

    with contextlib.suppress(Exception):
        protocol.update_live_status(
            repo,
            state_source="orchestrator_inferred",
            human_action="等待任务",
            detail_target="",
            event="verify finished",
        )

    return {
        "ran": ran_count > 0,
        "passed": failed_count == 0,
        "failed_count": failed_count,
        "not_found_count": not_found_count,
        "skipped_unsafe_count": skipped_unsafe_count,
        "probed_local_bins": existing_bins,
        "commands": results,
    }


def resolve_hygiene_tool_cmd(
    tool: str,
    *,
    search_path: str | None = None,
) -> tuple[list[str] | None, str]:
    """Resolve CLI tool via PATH first, falling back to `python -m <tool>` via find_spec."""
    exe = shutil.which(tool, path=search_path) if search_path is not None else shutil.which(tool)
    if exe:
        return ([exe], "PATH")
    try:
        spec = importlib.util.find_spec(tool)
    except (ImportError, ValueError):
        spec = None
    if spec is not None:
        return ([sys.executable, "-m", tool], "python -m")
    return (None, "missing")


def run_hygiene_gate(
    repo: Path | str,
    cfg: dict[str, Any] | None = None,
    *,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Run incremental ruff/vulture checks strictly on git-changed .py files."""
    _ = run_id
    repo_path = Path(repo)
    hg_cfg = protocol.hygiene_gate_settings(cfg)
    if not hg_cfg["enabled"]:
        return {
            "enabled": False,
            "ran": False,
            "passed": True,
            "failed_count": 0,
            "skipped_reason": "disabled",
            "files": [],
            "checks": [],
        }
    if not protocol.is_git_repo(repo_path):
        return {
            "enabled": True,
            "ran": False,
            "passed": True,
            "failed_count": 0,
            "skipped_reason": "not_git_repo",
            "files": [],
            "checks": [],
        }
    py_files = protocol.get_changed_python_files(repo_path)
    if not py_files:
        return {
            "enabled": True,
            "ran": False,
            "passed": True,
            "failed_count": 0,
            "skipped_reason": "no_changed_py_files",
            "files": [],
            "checks": [],
        }
    sub_env, _existing_bins, _probed_list = _build_verify_env_and_local_bins(repo_path)
    specs = (
        ("ruff", ["check", "--select", hg_cfg["ruff_select"], *py_files]),
        ("vulture", ["--min-confidence", str(hg_cfg["vulture_min_confidence"]), *py_files]),
    )
    checks: list[dict[str, Any]] = []
    ran_count = 0
    failed_count = 0
    for tool_name, tool_args in specs:
        base_cmd, resolution = resolve_hygiene_tool_cmd(tool_name, search_path=sub_env.get("PATH"))
        if not base_cmd:
            checks.append(
                {
                    "tool": tool_name,
                    "status": "skipped_missing",
                    "resolution": "missing",
                    "exit_code": None,
                    "error_excerpt": "",
                }
            )
            continue
        cmd = [*base_cmd, *tool_args]
        cmd_display = " ".join([tool_name, *tool_args[:3]]) if tool_name == "ruff" else " ".join([tool_name, *tool_args[:2]])
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_path),
                env=sub_env,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=hg_cfg["timeout_sec"],
            )
        except subprocess.TimeoutExpired:
            ran_count += 1
            failed_count += 1
            checks.append(
                {
                    "tool": tool_name,
                    "cmd": cmd_display,
                    "status": "timeout",
                    "resolution": resolution,
                    "exit_code": 124,
                    "error_excerpt": f"{tool_name} timed out after {hg_cfg['timeout_sec']}s",
                }
            )
            continue
        except OSError:
            checks.append(
                {
                    "tool": tool_name,
                    "status": "skipped_missing",
                    "resolution": "missing",
                    "exit_code": None,
                    "error_excerpt": "",
                }
            )
            continue
        ran_count += 1
        output = "\n".join(p.strip() for p in (proc.stdout, proc.stderr) if p and p.strip())
        if proc.returncode == 0:
            checks.append(
                {
                    "tool": tool_name,
                    "cmd": cmd_display,
                    "status": "passed",
                    "resolution": resolution,
                    "exit_code": 0,
                    "error_excerpt": "",
                }
            )
        else:
            failed_count += 1
            checks.append(
                {
                    "tool": tool_name,
                    "cmd": cmd_display,
                    "status": "failed",
                    "resolution": resolution,
                    "exit_code": int(proc.returncode),
                    "error_excerpt": _truncate_verify_error(output),
                }
            )
    if ran_count == 0:
        return {
            "enabled": True,
            "ran": False,
            "passed": True,
            "failed_count": 0,
            "skipped_reason": "tools_missing",
            "files": py_files,
            "checks": checks,
        }
    return {
        "enabled": True,
        "ran": True,
        "passed": failed_count == 0,
        "failed_count": failed_count,
        "skipped_reason": "",
        "files": py_files,
        "checks": checks,
    }


def _is_binary_bytes(data: bytes) -> bool:
    if b"\x00" in data[:8192]:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def capture_workspace_snapshot(
    repo: Path | str,
    *,
    max_file_bytes: int = SNAPSHOT_MAX_FILE_BYTES,
    ignore_dirs: frozenset[str] = SNAPSHOT_IGNORE_DIRS,
) -> dict[str, str]:
    """Capture deterministic {posix_rel_path: utf8_text} snapshot using pure stdlib."""
    root = Path(repo).resolve()
    snapshot: dict[str, str] = {}
    if not root.is_dir():
        return snapshot
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore_dirs)
        base = Path(dirpath)
        for fname in sorted(filenames):
            fpath = base / fname
            try:
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                if fpath.stat().st_size > max_file_bytes:
                    continue
                raw = fpath.read_bytes()
            except OSError:
                continue
            if _is_binary_bytes(raw):
                continue
            rel = fpath.relative_to(root).as_posix()
            snapshot[rel] = raw.decode("utf-8")
    return snapshot


def compute_snapshot_diff(
    before: dict[str, str],
    after: dict[str, str],
) -> tuple[list[str], str]:
    """Compare before/after snapshots and return (sorted files_changed, unified_diff)."""
    all_paths = sorted(set(before.keys()) | set(after.keys()))
    files_changed: list[str] = []
    chunks: list[str] = []
    for rel in all_paths:
        old_text = before.get(rel)
        new_text = after.get(rel)
        if old_text == new_text:
            continue
        files_changed.append(rel)
        old_lines = [] if old_text is None else old_text.splitlines(keepends=True)
        new_lines = [] if new_text is None else new_text.splitlines(keepends=True)
        fromfile = "/dev/null" if old_text is None else f"a/{rel}"
        tofile = "/dev/null" if new_text is None else f"b/{rel}"
        diff_lines = list(
            difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile, n=3)
        )
        if diff_lines:
            chunks.append("".join(diff_lines).rstrip("\n"))
        else:
            chunks.append(f"--- {fromfile}\n+++ {tofile}")
    unified = "\n".join(chunks).rstrip("\n") + ("\n" if chunks else "")
    return files_changed, unified


def write_snapshot_diff_file(repo: Path | str, diff_name: str, diff_text: str) -> Path:
    """Persist unified diff under .agent_team/diffs/ without polluting target repo."""
    diffs_dir = protocol.team_dir(repo) / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = _safe_run_component(diff_name)
    if safe_stem.endswith(".diff"):
        safe_stem = safe_stem[:-5] or "diff"
    target = diffs_dir / f"{safe_stem}.diff"
    target.write_text(diff_text, encoding="utf-8")
    return target


def _resolve_diff_file_path(repo: Path | str | None, diff_file: str | Path | None) -> Path | None:
    if not diff_file:
        return None
    candidate = Path(diff_file)
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    if repo is not None:
        joined = Path(repo).resolve() / candidate
        if joined.is_file():
            return joined
        team_joined = protocol.team_dir(repo) / "diffs" / candidate.name
        if team_joined.is_file():
            return team_joined
    return candidate if candidate.is_file() else None


def _latest_snapshot_diff_file(repo: Path | str | None) -> Path | None:
    if repo is None:
        return None
    diffs_dir = protocol.team_dir(repo) / "diffs"
    if not diffs_dir.is_dir():
        return None
    candidates = [p for p in diffs_dir.glob("*.diff") if p.is_file()]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return candidates[0]


def build_review_diff_context(
    repo: Path | str | None,
    *,
    git_diff: str = "",
    diff_file: str | Path | None = None,
    files_changed: list[str] | None = None,
    inline_diff_max_bytes: int = DEFAULT_INLINE_DIFF_MAX_BYTES,
    fallback_diff_name: str = "review",
) -> dict[str, Any]:
    """Build inline unified diff or pointer+summary block for Review prompts."""
    max_bytes = protocol._parse_nonneg_int(inline_diff_max_bytes, DEFAULT_INLINE_DIFF_MAX_BYTES)
    if max_bytes <= 0:
        max_bytes = DEFAULT_INLINE_DIFF_MAX_BYTES

    clean_files = sorted({str(p).strip().replace("\\", "/") for p in (files_changed or []) if str(p).strip()})
    diff_text = str(git_diff or "").strip()
    source = "git" if diff_text else "none"
    resolved_path = _resolve_diff_file_path(repo, diff_file)

    if not diff_text:
        if resolved_path is None:
            resolved_path = _latest_snapshot_diff_file(repo)
        if resolved_path is not None:
            try:
                diff_text = resolved_path.read_text(encoding="utf-8", errors="replace").strip()
                if diff_text:
                    source = "snapshot"
            except OSError:
                diff_text = ""

    diff_rel = ""
    if resolved_path is not None:
        if repo is not None:
            try:
                diff_rel = resolved_path.resolve().relative_to(Path(repo).resolve()).as_posix()
            except ValueError:
                diff_rel = str(resolved_path)
        else:
            diff_rel = str(resolved_path)
    elif diff_file:
        diff_rel = str(diff_file).replace("\\", "/")

    if not diff_text:
        return {
            "mode": "empty",
            "source": source,
            "diff_bytes": 0,
            "files_changed": clean_files,
            "diff_file": diff_rel,
            "prompt_block": "",
        }

    diff_bytes = len(diff_text.encode("utf-8", errors="replace"))
    files_block = "\n".join(f"- {p}" for p in clean_files) if clean_files else "- (see diff headers)"

    if diff_bytes <= max_bytes:
        prompt_block = (
            f"Unified diff ({source}, {diff_bytes} bytes <= {max_bytes} bytes). "
            f"{INLINE_DIFF_HARD_CONSTRAINT}\n"
            f"files_changed:\n{files_block}\n"
            f"```diff\n{diff_text}\n```"
        )
        return {
            "mode": "inline",
            "source": source,
            "diff_bytes": diff_bytes,
            "files_changed": clean_files,
            "diff_file": diff_rel,
            "prompt_block": prompt_block,
        }

    if not diff_rel and repo is not None:
        saved = write_snapshot_diff_file(repo, fallback_diff_name, diff_text + "\n")
        try:
            diff_rel = saved.resolve().relative_to(Path(repo).resolve()).as_posix()
        except ValueError:
            diff_rel = str(saved)

    excerpt_lines = diff_text.splitlines()[:40]
    excerpt = "\n".join(excerpt_lines)
    if len(excerpt.encode("utf-8", errors="replace")) > 2000:
        excerpt = excerpt.encode("utf-8", errors="replace")[:2000].decode("utf-8", errors="ignore")
    prompt_block = (
        f"Diff exceeds inline_diff_max_bytes ({diff_bytes} > {max_bytes}); "
        "do not scan unrelated directories—read the diff file or targeted files from files_changed directly.\n"
        f"files_changed:\n{files_block}\n"
        f"diff_file: {diff_rel or '(unavailable)'}\n"
        f"Truncated diff summary:\n```diff\n{excerpt}\n... [truncated]\n```"
    )
    return {
        "mode": "truncated_pointer",
        "source": source,
        "diff_bytes": diff_bytes,
        "files_changed": clean_files,
        "diff_file": diff_rel,
        "prompt_block": prompt_block,
    }


def get_git_diff_stat(repo: Path) -> str:
    """Return bounded git diff --stat and tracked-only git status --short -uno for repo."""
    return protocol.get_clean_git_diff_summary(repo)


def _first_summary_line(diff_stat: str, target_files: list[str] | None = None) -> str:
    candidates = [ln.strip() for ln in diff_stat.splitlines() if ln.strip() and not ln.strip().startswith("[")]
    if not candidates:
        return "(no git changes)"
    if target_files:
        norm_targets = [str(t).strip().replace("\\", "/") for t in target_files if str(t).strip()]
        target_names = [Path(t).name for t in norm_targets if t]
        for line in candidates:
            if any(t in line for t in norm_targets) or any(n in line for n in target_names):
                return line[:120]
    for line in candidates:
        if not line.startswith(".gitignore"):
            return line[:120]
    return candidates[0][:120]


def run_worker(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    role = args.role
    locked_mode = ROLE_MODE_LOCK[role]

    protocol.ensure_team_layout(repo)

    def _write_hb(state_name: str, task_id: str | None = None, last_activity: str = "idle") -> None:
        with contextlib.suppress(OSError):
            protocol.write_worker_heartbeat(
                repo,
                role,
                {
                    "pid": os.getpid(),
                    "role": role,
                    "task_id": task_id,
                    "state": state_name,
                    "last_activity": last_activity,
                    "updated_at": protocol.utc_now_iso(),
                },
            )

    _write_hb("idle", None, "idle")
    print(f"[worker:{role}] started repo={repo} mode={locked_mode} poll={args.poll}s", flush=True)

    task_conv_map: dict[str, str] = {}
    last_run_id: str | None = None
    warm_session: WarmStreamSession | None = None

    def _close_warm_session(reason: str = "") -> None:
        nonlocal warm_session
        if warm_session is not None:
            with contextlib.suppress(Exception):
                warm_session.close(reason)
            warm_session = None

    atexit.register(_close_warm_session)

    while True:
        task = protocol.read_task(repo, role)
        if task and isinstance(task.get("run_id"), str):
            run_id = task["run_id"]
            if run_id != last_run_id:
                existing_report = protocol.read_report(repo, role)
                if existing_report and existing_report.get("run_id") == run_id:
                    last_run_id = run_id
                else:
                    task_id = str(task.get("task_id", "unknown"))
                    round_num = int(task.get("round", 1))
                    prompt = str(task.get("prompt", ""))
                    profile = task.get("execution_profile") if isinstance(task.get("execution_profile"), dict) else {}
                    eff_model = args.model or (str(profile.get("model") or "").strip() or None)
                    eff_effort = args.effort or (str(profile.get("effort") or "").strip() or None)
                    raw_timeout = profile.get("timeout") if "timeout" in profile else task.get("timeout")
                    eff_timeout = protocol._parse_nonneg_int(raw_timeout, 0)
                    raw_idle = profile.get("idle_timeout") if "idle_timeout" in profile else task.get("idle_timeout")
                    eff_idle_timeout = protocol._parse_nonneg_int(raw_idle, 300)
                    eff_tier = str(profile.get("tier") or "")
                    if task.get("reset_context") and not task.get("resume_conversation_id"):
                        task_conv_map.pop(task_id, None)
                        resume_id = None
                    else:
                        resume_id = task.get("resume_conversation_id") or task_conv_map.get(task_id)
                    if role == "code" and not resume_id and "RESEARCH & BENCHMARK POLICY" not in prompt:
                        prompt = (
                            "RESEARCH & BENCHMARK POLICY: Never guess APIs or output boilerplate templates. "
                            "Check official docs / mature patterns / top industry benchmarks (e.g. Apple Design / HIG, Linear, Vercel) "
                            "and stay consistent with BLUEPRINT.md.\n\n"
                            + prompt
                        )

                    print(
                        f"\n[worker:{role}] executing task={task_id} round={round_num} "
                        f"run_id={run_id} resume={resume_id or 'NEW'} "
                        f"tier={eff_tier or 'default'} model={eff_model or 'auto'} effort={eff_effort or 'default'}",
                        flush=True,
                    )
                    live_state = protocol.load_state(repo)
                    live_phase = str(live_state.get("current_phase_id") or "")
                    live_progress = ""
                    for live_ph in live_state.get("phases") or []:
                        if isinstance(live_ph, dict) and str(live_ph.get("id") or "") == live_phase:
                            live_tasks = [t for t in (live_ph.get("tasks") or []) if isinstance(t, dict)]
                            done_n = sum(1 for t in live_tasks if t.get("status") in ("DONE", "SKIPPED"))
                            if live_tasks:
                                live_progress = f"{done_n}/{len(live_tasks)}"
                            break
                    with contextlib.suppress(Exception):
                        protocol.update_live_status(
                            repo,
                            phase=live_phase,
                            phase_progress=live_progress,
                            task_id=task_id,
                            role=role,
                            model=eff_model or "",
                            state_source="orchestrator_inferred",
                            human_action="等待模型响应",
                            detail_target="",
                            step_started_at=protocol.utc_now_iso(),
                            step_elapsed_sec=0,
                            event=f"task start {run_id}",
                        )
                    _write_hb("running", task_id, "thinking")
                    last_hb_act = "thinking"
                    last_hb_ts = time.monotonic()

                    def _on_activity(activity: str, detail_target: str = "") -> None:
                        nonlocal last_hb_act, last_hb_ts
                        now = time.monotonic()
                        if activity == last_hb_act and (now - last_hb_ts) < 1.0:
                            return
                        last_hb_act = activity
                        last_hb_ts = now
                        _write_hb("running", task_id, activity)
                        human_action = protocol.describe_activity(activity, detail_target)
                        try:
                            protocol.update_live_status(
                                repo,
                                phase=live_phase,
                                phase_progress=live_progress,
                                task_id=task_id,
                                role=role,
                                model=eff_model or "",
                                state_source="cli_event",
                                human_action=human_action,
                                detail_target=detail_target,
                                event=f"{activity} {detail_target}".strip(),
                            )
                            protocol.maybe_set_terminal_title(f"{task_id} {human_action}")
                        except Exception:
                            pass

                    task_cfg = protocol.load_team_config(repo)
                    sess_cfg = protocol.session_settings(task_cfg)
                    session_mode = str(
                        task.get("session_mode")
                        or profile.get("session_mode")
                        or sess_cfg["session_mode"]
                        or "legacy"
                    )
                    if session_mode not in ("legacy", "stream_json"):
                        session_mode = "legacy"
                    force_new_session = bool(
                        task.get("force_new_session") or profile.get("force_new_session")
                    )
                    pre_snapshot: dict[str, str] | None = (
                        capture_workspace_snapshot(repo) if role == "code" else None
                    )
                    try:
                        if session_mode == "stream_json":
                            if warm_session is None:
                                warm_session = WarmStreamSession(
                                    repo,
                                    role=role,
                                    mode=locked_mode,
                                    model=eff_model,
                                    effort=eff_effort,
                                    agy_bin=os.environ.get("AGY_BIN"),
                                    timeout=eff_timeout,
                                    idle_timeout=eff_idle_timeout,
                                    on_activity=_on_activity,
                                    print_progress=True,
                                    heartbeat_sec=20.0,
                                    warm_ttl_sec=float(sess_cfg["warm_ttl_sec"]),
                                    max_context_tokens=int(sess_cfg["max_context_tokens"]),
                                    max_turns=int(sess_cfg["max_turns"]),
                                    connect_retries=int(sess_cfg["connect_retries"]),
                                    connect_backoff_sec=float(sess_cfg["connect_backoff_sec"]),
                                )
                            else:
                                warm_session.warm_ttl_sec = float(sess_cfg["warm_ttl_sec"])
                                warm_session.max_context_tokens = int(sess_cfg["max_context_tokens"])
                                warm_session.max_turns = int(sess_cfg["max_turns"])
                                warm_session.connect_retries = int(sess_cfg["connect_retries"])
                                warm_session.connect_backoff_sec = float(sess_cfg["connect_backoff_sec"])
                            if force_new_session:
                                warm_session.close("forced_cold_session")
                            run_res = warm_session.run_turn(
                                prompt,
                                role=role,
                                mode=locked_mode,
                                model=eff_model,
                                effort=eff_effort,
                                timeout=eff_timeout,
                                idle_timeout=eff_idle_timeout,
                                on_activity=_on_activity,
                                print_progress=True,
                                heartbeat_sec=20.0,
                            )
                        else:
                            if warm_session is not None:
                                _close_warm_session()
                            run_res = run_agy(
                                prompt,
                                cwd=repo,
                                mode=locked_mode,
                                model=eff_model,
                                effort=eff_effort,
                                resume=resume_id,
                                timeout=eff_timeout,
                                idle_timeout=eff_idle_timeout,
                                stream=True,
                                on_activity=_on_activity,
                            )
                        exit_code, text, conversation_id, raw_error = run_res
                        usage = getattr(run_res, "usage", None) or {}
                    finally:
                        _write_hb("idle", None, "idle")
                    if conversation_id:
                        task_conv_map[task_id] = conversation_id

                    diff_stat = get_git_diff_stat(repo)
                    status = "DONE" if exit_code == 0 else "ERROR"
                    raw_targets = task.get("target_files") if isinstance(task.get("target_files"), list) else []
                    raw_verify = task.get("verify_cmds") if isinstance(task.get("verify_cmds"), list) else []
                    verify_result = None
                    hygiene_result = None
                    task_diff = ""
                    files_changed: list[str] = []
                    diff_file_rel = ""
                    diff_bytes = 0
                    if role == "code":
                        if exit_code == 0 and raw_verify and not task.get("skip_verify"):
                            clean_cmds = [str(c).strip() for c in raw_verify if str(c).strip()]
                            if clean_cmds:
                                _write_hb("running", task_id, "verify_gate")
                                try:
                                    with contextlib.suppress(Exception):
                                        protocol.update_live_status(
                                            repo,
                                            phase=live_phase,
                                            phase_progress=live_progress,
                                            task_id=task_id,
                                            role=role,
                                            model=eff_model or "",
                                            state_source="orchestrator_inferred",
                                            human_action="正在运行本地测试门禁",
                                            detail_target="",
                                            step_started_at=protocol.utc_now_iso(),
                                            step_elapsed_sec=0,
                                            event="verify gate start",
                                        )
                                    verify_result = run_safe_verify_cmds(repo, clean_cmds, run_id=run_id)
                                finally:
                                    _write_hb("idle", None, "idle")
                        if (
                            exit_code == 0
                            and not task.get("skip_verify")
                            and (verify_result is None or verify_result.get("passed", True))
                        ):
                            _write_hb("running", task_id, "hygiene_gate")
                            try:
                                hygiene_result = run_hygiene_gate(repo, task_cfg, run_id=run_id)
                            finally:
                                _write_hb("idle", None, "idle")
                        inline_max = protocol._parse_nonneg_int(
                            task_cfg.get("inline_diff_max_bytes"), DEFAULT_INLINE_DIFF_MAX_BYTES
                        )
                        if inline_max <= 0:
                            inline_max = DEFAULT_INLINE_DIFF_MAX_BYTES
                        post_snapshot = capture_workspace_snapshot(repo)
                        files_changed, snapshot_diff = compute_snapshot_diff(pre_snapshot or {}, post_snapshot)
                        if snapshot_diff:
                            saved_diff = write_snapshot_diff_file(repo, run_id, snapshot_diff)
                            try:
                                diff_file_rel = saved_diff.resolve().relative_to(repo).as_posix()
                            except ValueError:
                                diff_file_rel = str(saved_diff)
                        task_diff = protocol.get_scoped_git_diff(
                            repo, raw_targets, max_bytes=inline_max, max_lines=400
                        )
                        if not task_diff.strip() and snapshot_diff:
                            diff_bytes = len(snapshot_diff.encode("utf-8", errors="replace"))
                            if diff_bytes <= inline_max:
                                task_diff = snapshot_diff
                        else:
                            diff_bytes = len(task_diff.encode("utf-8", errors="replace"))
                        if (not diff_stat or diff_stat.strip() == "(no git changes)") and files_changed:
                            diff_stat = "\n".join(f"M {p}" for p in files_changed)
                    report = {
                        "task_id": task_id,
                        "run_id": run_id,
                        "role": role,
                        "round": round_num,
                        "status": status,
                        "exit_code": exit_code,
                        "text": text,
                        "conversation_id": conversation_id,
                        "usage": usage,
                        "verify_result": verify_result,
                        "hygiene_result": hygiene_result,
                        "task_diff": task_diff,
                        "files_changed": files_changed,
                        "diff_file": diff_file_rel,
                        "diff_bytes": diff_bytes,
                        "execution_profile": {
                            "tier": eff_tier or None,
                            "model": eff_model or "",
                            "effort": eff_effort or "",
                            "timeout": int(eff_timeout),
                            "idle_timeout": int(eff_idle_timeout),
                            "session_mode": session_mode,
                        },
                        "session_mode": session_mode,
                        "state_source": str(usage.get("state_source") or ""),
                        "fallback_reason": str(usage.get("fallback_reason") or ""),
                        "diff_stat": diff_stat,
                        "raw_error": raw_error,
                        "finished_at": protocol.utc_now_iso(),
                    }
                    protocol.write_report(repo, role, report)
                    summary = _first_summary_line(diff_stat, target_files=raw_targets)
                    board_note = (
                        f"task={task_id} r{round_num} status={status} exit={exit_code} "
                        f"tier={eff_tier or 'default'} effort={eff_effort or 'default'} "
                        f"conv={conversation_id or 'none'} diff={summary}"
                    )
                    if raw_error:
                        board_note += f" err={raw_error[:160]}"
                    protocol.append_board(repo, f"worker:{role}", board_note)
                    with contextlib.suppress(Exception):
                        protocol.update_live_status(
                            repo,
                            phase=live_phase,
                            phase_progress=live_progress,
                            task_id=task_id,
                            role=role,
                            model=eff_model or "",
                            state_source="orchestrator_inferred",
                            human_action="等待任务",
                            detail_target="",
                            event=f"report written {run_id} status={status}",
                        )
                    print(f"[worker:{role}] report written: {status} ({summary})", flush=True)
                    last_run_id = run_id
                    continue

        if args.stop_on_done:
            state = protocol.load_state(repo)
            if state.get("status") in ("DONE", "NEED_HUMAN", "FAILED"):
                print(f"[worker:{role}] state={state.get('status')}, exiting.", flush=True)
                return 0

        time.sleep(max(0.05, args.poll))


def main() -> int:
    parser = argparse.ArgumentParser(description="Role-locked agy worker (code=accept-edits, review=plan).")
    parser.add_argument("--repo", required=True, help="Target git repository path.")
    parser.add_argument("--role", required=True, choices=("code", "review"), help="Worker role.")
    parser.add_argument("--model", default=None, help="Optional model name.")
    parser.add_argument("--effort", default=None, help="Optional reasoning effort.")
    parser.add_argument("--poll", type=float, default=1.5, help="Task polling interval in seconds.")
    parser.add_argument("--stop-on-done", action="store_true", help="Exit when state reaches terminal status.")
    args = parser.parse_args()
    try:
        return run_worker(args)
    except KeyboardInterrupt:
        print(f"\n[worker:{args.role}] interrupted.", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
