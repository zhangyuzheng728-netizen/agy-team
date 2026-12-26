"""Zero-dependency stdio JSON-RPC 2.0 MCP server for D:\\agy-team."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

TEAM_DIR = Path(__file__).resolve().parent
if str(TEAM_DIR) not in sys.path:
    sys.path.insert(0, str(TEAM_DIR))

import protocol  # noqa: E402

SERVER_NAME = "agy-team"
SERVER_VERSION = "0.2.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_TAIL_LINES = 40
MAX_TAIL_LINES = 120
MAX_NOTE_LENGTH = 8000
FINAL_REPORT_MAX_LINES = 200
ALLOWED_EFFORTS = ("", "none", "low", "medium", "high", "xhigh", "max")
ALLOWED_START_MODES = ("auto", "wt", "background")
ALLOWED_PRESETS = protocol.VALID_PRESETS
ALLOWED_PHASE_MODES = protocol.VALID_PHASE_MODES
BLUEPRINT_MAX_LINES = 250
SERVER_VERSION = "0.3.0"


class ToolInputError(ValueError):
    """Raised when a tool argument fails validation or precondition checks."""


TOOLS: list[dict[str, Any]] = [
    {
        "name": "team_status",
        "description": (
            "Return a concise status summary of an agy-team run from "
            "<repo>/.agent_team/state.json, including current task/round, "
            "per-role status, NEED_HUMAN flag, and pending human inbox indicator."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Absolute path to the target git repository containing .agent_team/state.json.",
                }
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "team_read_board",
        "description": (
            "Read the most recent lines from <repo>/.agent_team/board.md "
            "(default 40, clamped to max 120 lines to protect context size)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Absolute path to the target git repository containing .agent_team/board.md.",
                },
                "tail_lines": {
                    "type": "integer",
                    "description": "Number of trailing lines to return (1-120; values above 120 are clamped).",
                    "default": DEFAULT_TAIL_LINES,
                    "minimum": 1,
                    "maximum": MAX_TAIL_LINES,
                },
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "team_send_human_note",
        "description": (
            "Atomically append a human directive (approval, correction, pause, or resume) "
            "to <repo>/.agent_team/inbox_human.md for the running Commander."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Absolute path to an existing git or .agent_team repository directory.",
                },
                "message": {
                    "type": "string",
                    "description": "Actionable instruction text for Commander (1-8000 characters).",
                    "minLength": 1,
                    "maxLength": MAX_NOTE_LENGTH,
                },
            },
            "required": ["repo", "message"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "team_launch_command",
        "description": (
            "Build a safely escaped PowerShell command invoking start_team.ps1 "
            "for launching the 3-pane Windows Terminal team. Does NOT execute wt.exe."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Absolute path to the existing target repository directory.",
                },
                "goal": {
                    "type": "string",
                    "description": "High-level goal string passed to Commander.",
                    "minLength": 1,
                },
                "commander_model": {
                    "type": "string",
                    "description": "Optional model override for Commander.",
                    "default": "",
                },
                "code_model": {
                    "type": "string",
                    "description": "Optional model override for Worker-Code.",
                    "default": "",
                },
                "review_model": {
                    "type": "string",
                    "description": "Optional model override for Worker-Review.",
                    "default": "",
                },
                "effort": {
                    "type": "string",
                    "description": "Optional reasoning effort level.",
                    "default": "",
                    "enum": list(ALLOWED_EFFORTS),
                },
                "preset": {
                    "type": "string",
                    "description": "Model tier routing preset (default: auto).",
                    "default": "auto",
                    "enum": list(ALLOWED_PRESETS),
                },
                "phase_mode": {
                    "type": "string",
                    "description": "Execution phase mode: blueprint (single gate then auto P1..Pn), single, or full_auto.",
                    "default": "blueprint",
                    "enum": list(ALLOWED_PHASE_MODES),
                },
                "resume_run": {
                    "type": "boolean",
                    "description": "Resume an interrupted run from existing state.json / BLUEPRINT.md / HANDOFF.md.",
                    "default": False,
                },
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "team_start",
        "description": (
            "Write <repo>/.agent_team/goal.txt and launch the agy-team asynchronously (non-blocking). "
            "mode='auto' tries start_team.ps1 / wt.exe first and falls back to detached background "
            "Python processes logging under <repo>/.agent_team/logs/."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Absolute path to the existing target repository directory.",
                },
                "goal": {
                    "type": "string",
                    "description": "High-level goal string written to goal.txt (optional when resume_run=true).",
                    "default": "",
                },
                "commander_model": {"type": "string", "default": ""},
                "code_model": {"type": "string", "default": ""},
                "review_model": {"type": "string", "default": ""},
                "effort": {"type": "string", "default": "", "enum": list(ALLOWED_EFFORTS)},
                "preset": {
                    "type": "string",
                    "description": "Model tier routing preset (default: auto).",
                    "default": "auto",
                    "enum": list(ALLOWED_PRESETS),
                },
                "phase_mode": {
                    "type": "string",
                    "description": "Execution phase mode: blueprint, single, or full_auto.",
                    "default": "blueprint",
                    "enum": list(ALLOWED_PHASE_MODES),
                },
                "resume_run": {
                    "type": "boolean",
                    "description": "Resume an interrupted run instead of planning from scratch.",
                    "default": False,
                },
                "mode": {
                    "type": "string",
                    "description": "Launch mode: auto (try wt then background fallback), wt, or background.",
                    "default": "auto",
                    "enum": list(ALLOWED_START_MODES),
                },
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "team_get_final_report",
        "description": (
            "Return <repo>/.agent_team/FINAL_REPORT.md (up to 200 lines) when finished, "
            "otherwise return current state.json progress and the last 15 lines of board.md."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Absolute path to the target repository containing .agent_team/.",
                }
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "team_get_blueprint",
        "description": (
            "Return <repo>/.agent_team/BLUEPRINT.md (up to 250 lines) along with current "
            "status, gate, phase_mode, current_phase, and planned phases for single-shot review."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Absolute path to the target repository containing .agent_team/.",
                }
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


def _validate_repo_dir(repo_arg: Any) -> Path:
    if not isinstance(repo_arg, str) or not repo_arg.strip():
        raise ToolInputError("Parameter 'repo' must be a non-empty string path.")
    if "\x00" in repo_arg:
        raise ToolInputError("Parameter 'repo' must not contain NUL bytes.")
    repo = Path(repo_arg.strip()).resolve()
    if not repo.exists() or not repo.is_dir():
        raise ToolInputError(
            f"Repository directory does not exist: {repo}. Provide an existing absolute directory path."
        )
    return repo


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _has_pending_inbox(repo: Path) -> bool:
    inbox = protocol.inbox_path(repo)
    if not inbox.exists():
        return False
    try:
        raw = inbox.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(
        line.strip() and not line.strip().startswith("#")
        for line in raw.splitlines()
    )


def _derive_role_status(repo: Path, role: str) -> dict[str, Any]:
    task = protocol.read_task(repo, role)
    report = protocol.read_report(repo, role)
    if not task and not report:
        return {"status": "IDLE", "task_id": None, "run_id": None, "round": None}
    if task and report and task.get("run_id") == report.get("run_id"):
        return {
            "status": report.get("status", "DONE"),
            "task_id": report.get("task_id"),
            "run_id": report.get("run_id"),
            "round": report.get("round"),
        }
    if task:
        return {
            "status": "RUNNING",
            "task_id": task.get("task_id"),
            "run_id": task.get("run_id"),
            "round": task.get("round"),
        }
    return {
        "status": report.get("status", "DONE"),
        "task_id": report.get("task_id"),
        "run_id": report.get("run_id"),
        "round": report.get("round"),
    }


def _handle_team_status(args: dict[str, Any]) -> str:
    repo = _validate_repo_dir(args.get("repo"))
    s_path = protocol.state_path(repo)
    if not s_path.is_file():
        raise ToolInputError(
            f"Team state file not found at {s_path}. Start agy-team in this repository first."
        )
    state = protocol.load_state(repo)
    tasks = state.get("tasks") if isinstance(state.get("tasks"), list) else []
    completed = sum(1 for t in tasks if isinstance(t, dict) and t.get("status") == "DONE")
    total = len(tasks)
    idx = state.get("current_task_index")
    current_task_id = None
    current_round = None
    if isinstance(idx, int) and 0 <= idx < total and isinstance(tasks[idx], dict):
        current_task_id = tasks[idx].get("id")
        current_round = tasks[idx].get("rounds_used")

    status = str(state.get("status") or "UNKNOWN")
    payload = {
        "repo": str(repo),
        "status": status,
        "gate": str(state.get("gate") or ""),
        "phase_mode": str(state.get("phase_mode") or "single"),
        "current_phase": str(state.get("current_phase_id") or ""),
        "work_branch": str(state.get("work_branch") or ""),
        "need_human": status == "NEED_HUMAN",
        "need_human_reason": str(state.get("need_human_reason") or ""),
        "goal": str(state.get("goal") or ""),
        "progress": {
            "completed": completed,
            "total": total,
            "current_task_id": current_task_id,
            "current_round": current_round,
            "max_rounds": state.get("max_rounds"),
        },
        "roles": {role: _derive_role_status(repo, role) for role in protocol.VALID_ROLES},
        "pending_human_inbox": _has_pending_inbox(repo),
        "updated_at": str(state.get("updated_at") or ""),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _handle_team_read_board(args: dict[str, Any]) -> str:
    repo = _validate_repo_dir(args.get("repo"))
    raw_tail = args.get("tail_lines", DEFAULT_TAIL_LINES)
    if isinstance(raw_tail, bool) or not isinstance(raw_tail, int):
        raise ToolInputError("Parameter 'tail_lines' must be an integer between 1 and 120.")
    if raw_tail < 1:
        raise ToolInputError("Parameter 'tail_lines' must be >= 1.")
    clamped = min(raw_tail, MAX_TAIL_LINES)

    b_path = protocol.board_path(repo)
    if not b_path.is_file():
        raise ToolInputError(
            f"Team board file not found at {b_path}. Start agy-team in this repository first."
        )
    lines = b_path.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    tail = lines[-clamped:] if total > 0 else []
    header = f"[board.md: last {len(tail)}/{total} lines (max={MAX_TAIL_LINES})]"
    if not tail:
        return f"{header}\n(empty)"
    return header + "\n" + "\n".join(tail)


def _handle_team_send_human_note(args: dict[str, Any]) -> str:
    repo = _validate_repo_dir(args.get("repo"))
    if not (protocol.team_dir(repo).exists() or (repo / ".git").exists()):
        raise ToolInputError(
            f"Directory {repo} is neither an agy-team workspace (.agent_team/) nor a git repository (.git)."
        )
    message = args.get("message")
    if not isinstance(message, str):
        raise ToolInputError("Parameter 'message' must be a string.")
    if "\x00" in message:
        raise ToolInputError("Parameter 'message' must not contain NUL bytes.")
    cleaned = message.strip()
    if not cleaned:
        raise ToolInputError("Parameter 'message' must not be empty.")
    if len(cleaned) > MAX_NOTE_LENGTH:
        raise ToolInputError(f"Parameter 'message' exceeds maximum length of {MAX_NOTE_LENGTH} characters.")

    protocol.ensure_team_layout(repo)
    inbox = protocol.inbox_path(repo)
    existing = ""
    if inbox.exists():
        try:
            existing = inbox.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            existing = ""
    content = f"{existing}\n{cleaned}\n" if existing else f"{cleaned}\n"
    protocol.atomic_write_text(inbox, content, encoding="utf-8")

    payload = {
        "ok": True,
        "inbox_path": str(inbox),
        "bytes_written": len(content.encode("utf-8")),
        "preview": cleaned[:120],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _validate_optional_model(name: str, value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ToolInputError(f"Parameter '{name}' must be a string.")
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ToolInputError(f"Parameter '{name}' must not contain newlines or NUL bytes.")
    return value.strip()


def _handle_team_launch_command(args: dict[str, Any]) -> str:
    repo = _validate_repo_dir(args.get("repo"))
    resume_run = bool(args.get("resume_run", False))
    goal_raw = args.get("goal", "")
    if goal_raw is None:
        goal_raw = ""
    if not isinstance(goal_raw, str) or "\x00" in goal_raw:
        raise ToolInputError("Parameter 'goal' must be a string without NUL bytes.")
    if not resume_run and not goal_raw.strip():
        raise ToolInputError("Parameter 'goal' must be a non-empty string unless resume_run=true.")
    goal_one_line = " ".join(part.strip() for part in goal_raw.splitlines() if part.strip())

    commander_model = _validate_optional_model("commander_model", args.get("commander_model", ""))
    code_model = _validate_optional_model("code_model", args.get("code_model", ""))
    review_model = _validate_optional_model("review_model", args.get("review_model", ""))

    effort_raw = args.get("effort", "")
    if effort_raw is None:
        effort = ""
    elif isinstance(effort_raw, str):
        effort = effort_raw.strip()
    else:
        raise ToolInputError("Parameter 'effort' must be a string.")
    if effort not in ALLOWED_EFFORTS:
        raise ToolInputError(
            f"Invalid 'effort' value {effort!r}. Allowed values: {', '.join(repr(x) for x in ALLOWED_EFFORTS)}."
        )

    preset_raw = args.get("preset", "auto")
    if not isinstance(preset_raw, str) or preset_raw.strip().lower() not in ALLOWED_PRESETS:
        raise ToolInputError(
            f"Invalid 'preset' value {preset_raw!r}. Allowed values: {', '.join(ALLOWED_PRESETS)}."
        )
    preset = preset_raw.strip().lower()

    phase_mode_raw = args.get("phase_mode", "blueprint")
    if not isinstance(phase_mode_raw, str) or phase_mode_raw.strip().lower() not in ALLOWED_PHASE_MODES:
        raise ToolInputError(
            f"Invalid 'phase_mode' value {phase_mode_raw!r}. Allowed values: {', '.join(ALLOWED_PHASE_MODES)}."
        )
    phase_mode = phase_mode_raw.strip().lower()

    script_path = TEAM_DIR / "start_team.ps1"
    parts = [
        "&",
        _ps_single_quote(str(script_path)),
        "-Repo",
        _ps_single_quote(str(repo)),
    ]
    if goal_one_line:
        parts.extend(["-Goal", _ps_single_quote(goal_one_line)])
    parts.extend([
        "-Preset",
        _ps_single_quote(preset),
        "-PhaseMode",
        _ps_single_quote(phase_mode),
    ])
    if resume_run:
        parts.append("-ResumeRun")
    if commander_model:
        parts.extend(["-CommanderModel", _ps_single_quote(commander_model)])
    if code_model:
        parts.extend(["-CodeModel", _ps_single_quote(code_model)])
    if review_model:
        parts.extend(["-ReviewModel", _ps_single_quote(review_model)])
    if effort:
        parts.extend(["-Effort", _ps_single_quote(effort)])

    payload = {
        "command": " ".join(parts),
        "script": str(script_path),
        "preset": preset,
        "phase_mode": phase_mode,
        "resume_run": resume_run,
        "executed": False,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _try_launch_wt(
    repo: Path,
    goal: str,
    commander_model: str,
    code_model: str,
    review_model: str,
    effort: str,
    preset: str,
    phase_mode: str = "blueprint",
    resume_run: bool = False,
) -> tuple[bool, dict[str, Any] | str]:
    if os.environ.get("AGY_TEAM_DISABLE_WT") == "1":
        return (False, "wt disabled by AGY_TEAM_DISABLE_WT")
    shell_exe = shutil.which("pwsh") or shutil.which("powershell.exe")
    wt_exe = shutil.which("wt.exe")
    if not shell_exe or not wt_exe:
        return (False, "pwsh/powershell.exe or wt.exe not found")
    script_path = TEAM_DIR / "start_team.ps1"
    if not script_path.is_file():
        return (False, f"start_team.ps1 not found at {script_path}")

    cmd = [
        shell_exe,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
        "-Repo",
        str(repo),
        "-Preset",
        preset,
        "-PhaseMode",
        phase_mode,
    ]
    if goal:
        cmd.extend(["-Goal", goal])
    if resume_run:
        cmd.append("-ResumeRun")
    if commander_model:
        cmd.extend(["-CommanderModel", commander_model])
    if code_model:
        cmd.extend(["-CodeModel", code_model])
    if review_model:
        cmd.extend(["-ReviewModel", review_model])
    if effort:
        cmd.extend(["-Effort", effort])

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (False, f"wt launch error: {exc}")

    stdout = proc.stdout or ""
    pid_match = re.search(r"LAUNCHED_WT_PID=(\d+)", stdout)
    if proc.returncode == 0 and pid_match:
        return (
            True,
            {
                "ok": True,
                "mode": "wt",
                "preset": preset,
                "phase_mode": phase_mode,
                "resume_run": resume_run,
                "pids": {"wt": int(pid_match.group(1))},
                "goal_file": str(protocol.goal_path(repo)),
                "report_path": str(protocol.final_report_path(repo)),
            },
        )
    detail = (proc.stderr or stdout or f"exit={proc.returncode}").strip()[:200]
    return (False, f"wt launch failed: {detail}")


def _spawn_detached(cmd: list[str], cwd: Path, log_path: Path, env: dict[str, str]) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if sys.platform == "win32":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            close_fds=True,
            creationflags=flags,
        )
    return int(proc.pid)


def _launch_background_team(
    repo: Path,
    goal_file: Path | None,
    commander_model: str,
    code_model: str,
    review_model: str,
    effort: str,
    preset: str = "auto",
    phase_mode: str = "blueprint",
    resume_run: bool = False,
    fallback_reason: str = "",
) -> dict[str, Any]:
    logs = protocol.logs_dir(repo)
    logs.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()

    code_cmd = [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code"]
    if not resume_run:
        code_cmd.append("--stop-on-done")
    if code_model:
        code_cmd.extend(["--model", code_model])
    if effort:
        code_cmd.extend(["--effort", effort])

    review_cmd = [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review"]
    if not resume_run:
        review_cmd.append("--stop-on-done")
    if review_model:
        review_cmd.extend(["--model", review_model])
    if effort:
        review_cmd.extend(["--effort", effort])

    commander_cmd = [
        sys.executable,
        str(TEAM_DIR / "commander.py"),
        "--repo",
        str(repo),
        "--preset",
        preset,
        "--phase-mode",
        phase_mode,
    ]
    if goal_file is not None and goal_file.is_file():
        commander_cmd.extend(["--goal-file", str(goal_file)])
    if resume_run:
        commander_cmd.append("--resume-run")
    if commander_model:
        commander_cmd.extend(["--model", commander_model])
    if effort:
        commander_cmd.extend(["--effort", effort])

    code_pid = _spawn_detached(code_cmd, repo, logs / "worker_code.log", env)
    review_pid = _spawn_detached(review_cmd, repo, logs / "worker_review.log", env)
    commander_pid = _spawn_detached(commander_cmd, repo, logs / "commander.log", env)

    result: dict[str, Any] = {
        "ok": True,
        "mode": "background",
        "preset": preset,
        "phase_mode": phase_mode,
        "resume_run": resume_run,
        "pids": {"commander": commander_pid, "code": code_pid, "review": review_pid},
        "goal_file": str(goal_file) if goal_file else "",
        "logs_dir": str(logs),
        "report_path": str(protocol.final_report_path(repo)),
    }
    if fallback_reason:
        result["fallback_reason"] = fallback_reason
    return result


def _handle_team_start(args: dict[str, Any]) -> str:
    repo = _validate_repo_dir(args.get("repo"))
    resume_run = bool(args.get("resume_run", False))
    goal_raw = args.get("goal", "")
    if goal_raw is None:
        goal_raw = ""
    if not isinstance(goal_raw, str) or "\x00" in goal_raw:
        raise ToolInputError("Parameter 'goal' must be a string without NUL bytes.")
    cleaned_goal = goal_raw.strip()
    if not resume_run and not cleaned_goal:
        raise ToolInputError("Parameter 'goal' must be a non-empty string unless resume_run=true.")

    commander_model = _validate_optional_model("commander_model", args.get("commander_model", ""))
    code_model = _validate_optional_model("code_model", args.get("code_model", ""))
    review_model = _validate_optional_model("review_model", args.get("review_model", ""))

    effort_raw = args.get("effort", "")
    effort = effort_raw.strip() if isinstance(effort_raw, str) else "" if effort_raw is None else None
    if effort is None or effort not in ALLOWED_EFFORTS:
        raise ToolInputError(
            f"Invalid 'effort' value {effort_raw!r}. Allowed values: {', '.join(repr(x) for x in ALLOWED_EFFORTS)}."
        )

    preset_raw = args.get("preset", "auto")
    if not isinstance(preset_raw, str) or preset_raw.strip().lower() not in ALLOWED_PRESETS:
        raise ToolInputError(
            f"Invalid 'preset' value {preset_raw!r}. Allowed values: {', '.join(ALLOWED_PRESETS)}."
        )
    preset = preset_raw.strip().lower()

    phase_mode_raw = args.get("phase_mode", "blueprint")
    if not isinstance(phase_mode_raw, str) or phase_mode_raw.strip().lower() not in ALLOWED_PHASE_MODES:
        raise ToolInputError(
            f"Invalid 'phase_mode' value {phase_mode_raw!r}. Allowed values: {', '.join(ALLOWED_PHASE_MODES)}."
        )
    phase_mode = phase_mode_raw.strip().lower()

    mode_raw = args.get("mode", "auto")
    if not isinstance(mode_raw, str) or mode_raw.strip() not in ALLOWED_START_MODES:
        raise ToolInputError(
            f"Invalid 'mode' value {mode_raw!r}. Allowed values: {', '.join(ALLOWED_START_MODES)}."
        )
    mode = mode_raw.strip()

    protocol.ensure_team_layout(repo)
    protocol.logs_dir(repo).mkdir(parents=True, exist_ok=True)
    goal_file = protocol.goal_path(repo)
    if cleaned_goal:
        protocol.atomic_write_text(goal_file, cleaned_goal, encoding="utf-8")
    elif not goal_file.is_file():
        goal_file = None  # type: ignore[assignment]

    if mode == "background":
        payload = _launch_background_team(
            repo,
            goal_file,
            commander_model,
            code_model,
            review_model,
            effort,
            preset=preset,
            phase_mode=phase_mode,
            resume_run=resume_run,
        )
        return json.dumps(payload, ensure_ascii=False, indent=2)

    ok, wt_result = _try_launch_wt(
        repo,
        cleaned_goal,
        commander_model,
        code_model,
        review_model,
        effort,
        preset=preset,
        phase_mode=phase_mode,
        resume_run=resume_run,
    )
    if ok and isinstance(wt_result, dict):
        return json.dumps(wt_result, ensure_ascii=False, indent=2)

    reason = str(wt_result)
    if mode == "wt":
        raise ToolInputError(f"Failed to launch team via wt.exe: {reason}")

    payload = _launch_background_team(
        repo,
        goal_file,
        commander_model,
        code_model,
        review_model,
        effort,
        preset=preset,
        phase_mode=phase_mode,
        resume_run=resume_run,
        fallback_reason=reason,
    )
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _handle_team_get_final_report(args: dict[str, Any]) -> str:
    repo = _validate_repo_dir(args.get("repo"))
    report_text, _ = protocol.read_final_report(repo, max_lines=FINAL_REPORT_MAX_LINES)
    if report_text is not None:
        return report_text

    has_state = protocol.state_path(repo).is_file()
    has_board = protocol.board_path(repo).is_file()
    if not has_state and not has_board:
        raise ToolInputError(
            f"No agy-team report, state.json, or board.md found in {protocol.team_dir(repo)}."
        )

    status_summary = json.loads(_handle_team_status({"repo": str(repo)})) if has_state else None
    board_tail: list[str] = []
    if has_board:
        lines = protocol.board_path(repo).read_text(encoding="utf-8", errors="replace").splitlines()
        board_tail = lines[-15:]

    payload = {
        "ready": False,
        "report_path": str(protocol.final_report_path(repo)),
        "status": status_summary,
        "board_tail": board_tail,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _handle_team_get_blueprint(args: dict[str, Any]) -> str:
    repo = _validate_repo_dir(args.get("repo"))
    bp_text, total_lines = protocol.read_blueprint(repo, max_lines=BLUEPRINT_MAX_LINES)
    has_state = protocol.state_path(repo).is_file()
    if bp_text is None and not has_state:
        raise ToolInputError(
            f"No BLUEPRINT.md or state.json found in {protocol.team_dir(repo)}."
        )
    state = protocol.load_state(repo) if has_state else {}
    phases_raw = state.get("phases") if isinstance(state.get("phases"), list) else []
    phases_summary = [
        {
            "id": p.get("id"),
            "title": p.get("title"),
            "tier": p.get("tier"),
            "status": p.get("status"),
            "commit": p.get("commit", ""),
        }
        for p in phases_raw
        if isinstance(p, dict)
    ]
    payload = {
        "ready": bp_text is not None,
        "blueprint_path": str(protocol.blueprint_path(repo)),
        "status": str(state.get("status") or ""),
        "gate": str(state.get("gate") or ""),
        "phase_mode": str(state.get("phase_mode") or ""),
        "current_phase": str(state.get("current_phase_id") or ""),
        "phases": phases_summary,
        "total_lines": total_lines,
        "blueprint": bp_text or "",
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


TOOL_HANDLERS = {
    "team_status": _handle_team_status,
    "team_read_board": _handle_team_read_board,
    "team_send_human_note": _handle_team_send_human_note,
    "team_launch_command": _handle_team_launch_command,
    "team_start": _handle_team_start,
    "team_get_final_report": _handle_team_get_final_report,
    "team_get_blueprint": _handle_team_get_blueprint,
}


def _send_json(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8"))
    sys.stdout.buffer.flush()


def _send_result(msg_id: Any, result: dict[str, Any]) -> None:
    _send_json({"jsonrpc": "2.0", "id": msg_id, "result": result})


def _send_error(msg_id: Any, code: int, message: str, data: Any = None) -> None:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    _send_json({"jsonrpc": "2.0", "id": msg_id, "error": err})


def _handle_request(msg: dict[str, Any]) -> None:
    has_id = "id" in msg
    msg_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params")

    if msg.get("jsonrpc") != "2.0" or not isinstance(method, str):
        if has_id:
            _send_error(msg_id, -32600, "Invalid JSON-RPC 2.0 request.")
        return

    if not has_id:
        if method == "notifications/initialized":
            return
        return

    if method == "initialize":
        client_version = ""
        if isinstance(params, dict) and isinstance(params.get("protocolVersion"), str):
            client_version = params["protocolVersion"]
        negotiated = (
            client_version
            if client_version in SUPPORTED_PROTOCOL_VERSIONS
            else "2024-11-05"
        )
        _send_result(
            msg_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
        return

    if method == "ping":
        _send_result(msg_id, {})
        return

    if method == "tools/list":
        _send_result(msg_id, {"tools": TOOLS})
        return

    if method == "tools/call":
        if not isinstance(params, dict):
            _send_error(msg_id, -32602, "params must be an object for tools/call.")
            return
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or name not in TOOL_HANDLERS:
            _send_error(msg_id, -32602, f"Unknown tool: {name!r}")
            return
        if not isinstance(arguments, dict):
            _send_error(msg_id, -32602, "params.arguments must be an object.")
            return
        try:
            text = TOOL_HANDLERS[name](arguments)
        except ToolInputError as exc:
            _send_result(
                msg_id,
                {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            )
            return
        except Exception as exc:  # pragma: no cover - defensive boundary
            sys.stderr.write(f"[agy-team-mcp] tool {name} failed: {exc}\n")
            sys.stderr.flush()
            _send_result(
                msg_id,
                {
                    "content": [{"type": "text", "text": f"Error: internal failure in {name}: {exc}"}],
                    "isError": True,
                },
            )
            return

        _send_result(
            msg_id,
            {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            },
        )
        return

    _send_error(msg_id, -32601, f"Method not found: {method}")


def main() -> int:
    while True:
        raw_line = sys.stdin.buffer.readline()
        if not raw_line:
            break
        try:
            line = raw_line.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            _send_error(None, -32700, f"Invalid UTF-8 input: {exc}")
            continue
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            _send_error(None, -32700, f"Parse error: {exc.msg}")
            continue
        if not isinstance(msg, dict):
            _send_error(None, -32600, "Request must be a JSON object.")
            continue
        _handle_request(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
