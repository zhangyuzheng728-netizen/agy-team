"""Shared filesystem protocol and atomic IO for D:\\agy-team."""

from __future__ import annotations

from contextlib import contextmanager, suppress
import copy
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import uuid

TEAM_DIR_NAME = ".agent_team"
VALID_ROLES = ("code", "review")
VALID_TIERS = ("light", "standard", "heavy")
VALID_EFFORTS = ("low", "medium", "high", "xhigh")
VALID_PRESETS = ("auto", "economy", "balanced", "heavy", "eco")
VALID_PHASE_MODES = ("blueprint", "single", "full_auto")
VALID_STATE_SOURCES = ("cli_event", "orchestrator_inferred")
_LIVE_STATUS_MAX_DETAIL = 80
_LIVE_STATUS_MAX_EVENTS = 8
KNOWN_AGY_MODELS: frozenset[str] = frozenset(
    {
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-low",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-high",
        "gemini-helium-low",
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-helium-xhigh",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "claude-opus-5-5-low",
        "claude-opus-5-5-medium",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-low",
        "claude-sonnet-5-5-medium",
        "claude-sonnet-5-5-high",
    }
)
_KNOWN_MODEL_PREFIXES = (
    "gemini-4-neon-",
    "gemini-4-carbon-",
    "gemini-helium-",
    "gemini-4-hydrogen-",
    "claude-opus-5-5-",
    "claude-sonnet-5-5-",
)
_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh")
GLOBAL_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
BOARD_HEADER = "# Agent Team Board\n\n"
HANDOFF_HEADER = "# Phase Handoff Log\n\n"
_REPLACE_RETRIES = 10
_REPLACE_DELAY_SEC = 0.05

ECO_MODEL_ROUTES: dict[str, Any] = {
    "planner": {"model": "gemini-helium-medium", "effort": "medium"},
    "light": {
        "code": {"model": "gemini-helium-medium", "effort": "medium"},
        "review": {"model": "gemini-helium-medium", "effort": "medium"},
    },
    "standard": {
        "code": {"model": "gemini-4-neon-medium", "effort": "medium"},
        "review": {"model": "gemini-helium-medium", "effort": "medium"},
    },
    "heavy": {
        "code": {"model": "gemini-4-neon-high", "effort": "high"},
        "review": {"model": "gemini-4-neon-high", "effort": "high"},
        "review_xhigh": {"model": "gemini-4-neon-xhigh", "effort": "xhigh"},
    },
}

DEFAULT_TEAM_CONFIG: dict[str, Any] = {
    "default_preset": "auto",
    "default_phase_mode": "blueprint",
    "max_phases": 6,
    "enable_phase_review": False,
    "idle_timeout": 300,
    "check_interval_sec": 120,
    "max_verify_retries": 2,
    "hygiene_gate": {
        "enabled": True,
        "changed_files_only": True,
        "ruff_select": "F,SIM",
        "vulture_min_confidence": 80,
        "timeout_sec": 30,
    },
    "cache_stale_rebuild_sec": 900,
    "cache_stale_min_ctx": 30000,
    "warn_calls_per_round": 30,
    "session_mode": "legacy",
    "stream_json_warm_ttl_sec": 90,
    "stream_json_max_context_tokens": 80000,
    "stream_json_max_turns": 12,
    "stream_json_connect_retries": 2,
    "stream_json_connect_backoff_sec": 0.2,
    "commander": {"model": "gemini-4-neon-high", "effort": "high", "timeout": 0},
    "planner": {"model": "gemini-4-neon-medium", "effort": "medium", "timeout": 0},
    "tiers": {
        "light": {
            "code": {"model": "gemini-4-neon-medium", "effort": "medium", "timeout": 0},
            "review": {"model": "gemini-4-neon-medium", "effort": "medium", "timeout": 0},
        },
        "standard": {
            "code": {"model": "gemini-4-neon-high", "effort": "high", "timeout": 0},
            "review": {"model": "gemini-4-neon-medium", "effort": "medium", "timeout": 0},
        },
        "heavy": {
            "code": {"model": "gemini-4-neon-high", "effort": "high", "timeout": 0},
            "review": {"model": "gemini-4-neon-high", "effort": "high", "timeout": 0},
            "review_xhigh": {"model": "gemini-4-neon-xhigh", "effort": "xhigh", "timeout": 0},
        },
    },
    "pricing_reference": {
        "disclaimer": "仅为本机可编辑参考牌价与缓存倍数假设，非服务端最终计费规则或账户真实余量。",
        "currency": "USD",
        "unit": "per_million_tokens",
        "cache_read_multiplier": 0.1,
        "default": {"input_per_million": 1.25, "output_per_million": 10.0},
        "models": {},
    },
    "budget_guards": {
        "max_recorded_est_5h_usd": 0,
        "max_recorded_est_7d_usd": 0,
    },
    "presets": {
        "auto": {
            "default_tier": "standard",
            "min_tier": "light",
            "max_tier": "heavy",
            "allow_dynamic_tier": True,
            "escalate_on_revise": True,
        },
        "economy": {
            "default_tier": "light",
            "min_tier": "light",
            "max_tier": "light",
            "allow_dynamic_tier": False,
            "escalate_on_revise": False,
        },
        "balanced": {
            "default_tier": "standard",
            "min_tier": "standard",
            "max_tier": "heavy",
            "allow_dynamic_tier": False,
            "escalate_on_revise": True,
        },
        "heavy": {
            "default_tier": "heavy",
            "min_tier": "heavy",
            "max_tier": "heavy",
            "allow_dynamic_tier": False,
            "escalate_on_revise": False,
        },
        "eco": {
            "default_tier": "standard",
            "min_tier": "light",
            "max_tier": "heavy",
            "allow_dynamic_tier": True,
            "escalate_on_revise": True,
            "model_routes": copy.deepcopy(ECO_MODEL_ROUTES),
        },
    },
}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format (second precision)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def team_dir(repo: Path | str) -> Path:
    return Path(repo) / TEAM_DIR_NAME


def state_path(repo: Path | str) -> Path:
    return team_dir(repo) / "state.json"


def board_path(repo: Path | str) -> Path:
    return team_dir(repo) / "board.md"


def inbox_path(repo: Path | str) -> Path:
    return team_dir(repo) / "inbox_human.md"


def goal_path(repo: Path | str) -> Path:
    return team_dir(repo) / "goal.txt"


def final_report_path(repo: Path | str) -> Path:
    return team_dir(repo) / "FINAL_REPORT.md"


def logs_dir(repo: Path | str) -> Path:
    return team_dir(repo) / "logs"


def blueprint_path(repo: Path | str) -> Path:
    return team_dir(repo) / "BLUEPRINT.md"


def handoff_path(repo: Path | str) -> Path:
    return team_dir(repo) / "HANDOFF.md"


def write_blueprint(repo: Path | str, content: str) -> Path:
    target = blueprint_path(repo)
    atomic_write_text(target, content, encoding="utf-8")
    return target


def read_blueprint(repo: Path | str, max_lines: int = 250) -> tuple[str | None, int]:
    """Return (text_or_none, total_line_count) for .agent_team/BLUEPRINT.md."""
    target = blueprint_path(repo)
    if not target.is_file():
        return (None, 0)
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    if max_lines > 0 and total > max_lines:
        body = "\n".join(lines[:max_lines])
        return (f"{body}\n[truncated: showing first {max_lines}/{total} lines]", total)
    return ("\n".join(lines), total)


def append_handoff(repo: Path | str, section_md: str) -> Path:
    """Append a condensed phase handoff section to .agent_team/HANDOFF.md atomically under lock."""
    target = handoff_path(repo)
    with _file_lock(team_dir(repo) / ".handoff.lock"):
        existing = HANDOFF_HEADER
        if target.is_file():
            try:
                existing = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                existing = HANDOFF_HEADER
        if existing and not existing.endswith("\n\n"):
            existing = existing.rstrip("\n") + "\n\n"
        updated = existing + section_md.strip() + "\n\n"
        atomic_write_text(target, updated, encoding="utf-8")
    return target


def read_handoff(repo: Path | str, max_chars: int = 6000) -> str:
    """Return trailing max_chars of .agent_team/HANDOFF.md with brief retry for Windows IO."""
    target = handoff_path(repo)
    if not target.is_file():
        return ""
    raw = ""
    for attempt in range(4):
        try:
            raw = target.read_text(encoding="utf-8", errors="replace").strip()
            break
        except FileNotFoundError:
            return ""
        except PermissionError:
            if attempt + 1 < 4:
                time.sleep(0.03)
        except OSError:
            return ""
    if max_chars > 0 and len(raw) > max_chars:
        return "...(earlier handoff truncated)...\n" + raw[-max_chars:]
    return raw


def _run_git(repo: Path | str, git_args: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *git_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def is_git_repo(repo: Path | str) -> bool:
    return _resolve_git_dir(Path(repo)) is not None


def git_current_branch(repo: Path | str) -> str:
    if not is_git_repo(repo):
        return ""
    try:
        proc = _run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def git_has_commits(repo: Path | str) -> bool:
    if not is_git_repo(repo):
        return False
    try:
        proc = _run_git(repo, ["rev-parse", "--verify", "HEAD"])
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def git_is_clean(repo: Path | str) -> bool:
    if not is_git_repo(repo):
        return False
    try:
        proc = _run_git(repo, ["status", "--porcelain"])
        return proc.returncode == 0 and not proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False


def create_safe_work_branch(repo: Path | str, run_id: str) -> tuple[str | None, str]:
    """Create agy-team/<run_id> only when repo is git with commits and clean tree."""
    if not is_git_repo(repo):
        return (None, "not a git repository")
    if not git_has_commits(repo):
        return (None, "repository has no commits")
    cur_branch = git_current_branch(repo)
    if cur_branch.startswith("agy-team/"):
        return (cur_branch, "reused existing agy-team branch")
    if not git_is_clean(repo):
        return (None, "working tree has uncommitted changes")
    target_branch = f"agy-team/{run_id}"
    try:
        proc = _run_git(repo, ["checkout", "-b", target_branch])
        if proc.returncode == 0:
            return (target_branch, "created")
        return (None, (proc.stderr or proc.stdout).strip()[:200] or f"exit={proc.returncode}")
    except (OSError, subprocess.SubprocessError) as exc:
        return (None, str(exc)[:200])


def safe_local_phase_commit(
    repo: Path | str,
    phase_id: str,
    title: str,
    expected_branch: str,
) -> tuple[bool, str]:
    """Locally commit phase work strictly on an agy-team/* branch (never push)."""
    if not expected_branch or not expected_branch.startswith("agy-team/"):
        return (False, f"refusing to commit on non-agy-team branch {expected_branch!r}")
    cur = git_current_branch(repo)
    if cur != expected_branch:
        return (False, f"branch mismatch: current={cur!r}, expected={expected_branch!r}")
    if git_is_clean(repo):
        return (True, "no changes")
    clean_title = " ".join(str(title or phase_id).split())[:60]
    msg = f"chore(agy-team): complete {phase_id} - {clean_title}"
    try:
        add_proc = _run_git(repo, ["add", "-A"])
        if add_proc.returncode != 0:
            return (False, (add_proc.stderr or add_proc.stdout).strip()[:200])
        commit_proc = _run_git(repo, ["commit", "-m", msg])
        if commit_proc.returncode != 0:
            return (False, (commit_proc.stderr or commit_proc.stdout).strip()[:200])
        sha_proc = _run_git(repo, ["rev-parse", "--short", "HEAD"])
        sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else "committed"
        return (True, sha)
    except (OSError, subprocess.SubprocessError) as exc:
        return (False, str(exc)[:200])


def repo_config_path(repo: Path | str) -> Path:
    return team_dir(repo) / "config.json"


def normalize_tier(tier: Any, default: str = "standard") -> str:
    """Strictly validate a tier against the whitelist, falling back to default."""
    if isinstance(tier, str):
        val = tier.strip().lower()
        if val in VALID_TIERS:
            return val
    return default if default in VALID_TIERS else "standard"


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_team_config(
    repo: Path | str | None = None,
    preset: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load merged config: CLI overrides > repo config > global config > built-in defaults."""
    merged = copy.deepcopy(DEFAULT_TEAM_CONFIG)
    for cfg_path in (GLOBAL_CONFIG_PATH, repo_config_path(repo) if repo is not None else None):
        if cfg_path is not None and cfg_path.is_file():
            data = read_json(cfg_path, default=None)
            if isinstance(data, dict):
                merged = _deep_merge(merged, data)

    presets = merged.get("presets") if isinstance(merged.get("presets"), dict) else {}
    requested = (preset or "").strip().lower() if isinstance(preset, str) else ""
    cfg_default = str(merged.get("default_preset") or "auto").strip().lower()
    if requested in presets:
        active_preset = requested
    elif cfg_default in presets:
        active_preset = cfg_default
    else:
        active_preset = "auto"

    merged["active_preset"] = active_preset
    merged["overrides"] = copy.deepcopy(overrides or {})
    return merged


def _parse_nonneg_int(val: Any, default: int) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
        return int(val)
    return default


def _apply_profile_overrides(profile: dict[str, Any], override: dict[str, Any] | None) -> None:
    if not isinstance(override, dict):
        return
    model = override.get("model")
    if isinstance(model, str) and model.strip():
        profile["model"] = model.strip()
    effort = override.get("effort")
    if isinstance(effort, str) and effort.strip():
        profile["effort"] = effort.strip()
    timeout = override.get("timeout")
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout >= 0:
        profile["timeout"] = int(timeout)
    idle_timeout = override.get("idle_timeout")
    if isinstance(idle_timeout, (int, float)) and not isinstance(idle_timeout, bool) and idle_timeout >= 0:
        profile["idle_timeout"] = int(idle_timeout)


def validate_model_effort_pair(model: str, effort: str, label: str = "") -> list[str]:
    """Validate a (model, effort) combination against known agy model/effort semantics."""
    errors: list[str] = []
    prefix = f"{label}: " if label else ""
    m = str(model or "").strip()
    e = str(effort or "").strip().lower()
    if e and e not in VALID_EFFORTS:
        errors.append(f"{prefix}invalid effort {effort!r} (allowed: {', '.join(VALID_EFFORTS)})")
    if m:
        if any(m.startswith(p) for p in _KNOWN_MODEL_PREFIXES) and m not in KNOWN_AGY_MODELS:
            errors.append(f"{prefix}unknown or unsupported agy model {m!r}")
        for suffix in _EFFORT_SUFFIXES:
            if m.endswith(f"-{suffix}"):
                if e and e != suffix:
                    errors.append(
                        f"{prefix}model/effort mismatch: model={m!r} implies effort={suffix!r}, got {e!r}"
                    )
                break
    return errors


def validate_team_config(cfg: dict[str, Any]) -> list[str]:
    """Statically validate commander, tier, review_xhigh, and override (model, effort) pairs."""
    errors: list[str] = []
    if not isinstance(cfg, dict):
        return ["team config must be a JSON object"]

    cmd = cfg.get("commander")
    if isinstance(cmd, dict):
        errors.extend(
            validate_model_effort_pair(
                str(cmd.get("model") or ""),
                str(cmd.get("effort") or ""),
                label="commander",
            )
        )

    planner = cfg.get("planner")
    if isinstance(planner, dict):
        errors.extend(
            validate_model_effort_pair(
                str(planner.get("model") or ""),
                str(planner.get("effort") or ""),
                label="planner",
            )
        )

    tiers = cfg.get("tiers")
    if isinstance(tiers, dict):
        for tier_name in VALID_TIERS:
            t_entry = tiers.get(tier_name)
            if not isinstance(t_entry, dict):
                continue
            for role_key in ("code", "review", "review_xhigh"):
                r_entry = t_entry.get(role_key)
                if not isinstance(r_entry, dict):
                    continue
                errors.extend(
                    validate_model_effort_pair(
                        str(r_entry.get("model") or ""),
                        str(r_entry.get("effort") or ""),
                        label=f"tiers.{tier_name}.{role_key}",
                    )
                )

    presets = cfg.get("presets")
    if isinstance(presets, dict):
        for preset_name, p_entry in presets.items():
            if not isinstance(p_entry, dict):
                continue
            routes = p_entry.get("model_routes")
            if not isinstance(routes, dict):
                continue
            planner_route = routes.get("planner")
            if isinstance(planner_route, dict):
                errors.extend(
                    validate_model_effort_pair(
                        str(planner_route.get("model") or ""),
                        str(planner_route.get("effort") or ""),
                        label=f"presets.{preset_name}.model_routes.planner",
                    )
                )
            for tier_name in VALID_TIERS:
                tier_route = routes.get(tier_name)
                if not isinstance(tier_route, dict):
                    continue
                for role_key in ("code", "review", "review_xhigh"):
                    r_route = tier_route.get(role_key)
                    if not isinstance(r_route, dict):
                        continue
                    errors.extend(
                        validate_model_effort_pair(
                            str(r_route.get("model") or ""),
                            str(r_route.get("effort") or ""),
                            label=f"presets.{preset_name}.model_routes.{tier_name}.{role_key}",
                        )
                    )

    overrides = cfg.get("overrides")
    if isinstance(overrides, dict):
        for role_key, ov in overrides.items():
            if not isinstance(ov, dict):
                continue
            errors.extend(
                validate_model_effort_pair(
                    str(ov.get("model") or ""),
                    str(ov.get("effort") or ""),
                    label=f"overrides.{role_key}",
                )
            )
    return errors


def assert_valid_team_config(cfg: dict[str, Any]) -> None:
    """Raise ValueError if team config contains invalid model/effort pairs."""
    errors = validate_team_config(cfg)
    if errors:
        raise ValueError("Invalid team config: " + "; ".join(errors))


_HYGIENE_IGNORE_DIRS = frozenset({".agent_team", ".git", "__pycache__", ".venv", "venv", "node_modules"})


def get_changed_python_files(repo: Path | str) -> list[str]:
    """Return sorted repo-relative POSIX paths of existing changed/untracked .py files."""
    repo_path = Path(repo)
    if not is_git_repo(repo_path):
        return []
    candidates: list[str] = []
    for git_args in (
        ["-c", "core.quotepath=false", "diff", "--name-only", "--diff-filter=ACMR"],
        ["-c", "core.quotepath=false", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        ["-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"],
    ):
        try:
            proc = _run_git(repo_path, git_args, timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and proc.stdout:
            candidates.extend(ln.strip() for ln in proc.stdout.splitlines() if ln.strip())
    result: list[str] = []
    for rel in _filter_safe_rel_paths(candidates):
        if not rel.lower().endswith(".py"):
            continue
        if any(seg in _HYGIENE_IGNORE_DIRS for seg in rel.split("/")[:-1]):
            continue
        if (repo_path / rel).is_file():
            result.append(rel)
    return sorted(set(result))


def get_clean_git_diff_summary(
    repo: Path | str,
    *,
    max_lines: int = 80,
    max_chars: int = 3000,
) -> str:
    """Return bounded git diff --stat and tracked-only git status --short -uno."""
    sections: list[str] = []
    for label, git_args in (
        ("diff --stat", ["git", "-C", str(repo), "diff", "--stat"]),
        ("status --short -uno", ["git", "-C", str(repo), "status", "--short", "-uno"]),
    ):
        try:
            proc = subprocess.run(
                git_args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                sections.append(f"[{label}]\n{proc.stdout.strip()}")
        except (OSError, subprocess.SubprocessError):
            continue
    if not sections:
        return "(no git changes)"
    text = "\n".join(sections)
    lines = text.splitlines()
    omitted_lines = 0
    if max_lines > 0 and len(lines) > max_lines:
        omitted_lines = len(lines) - max_lines
        text = "\n".join(lines[:max_lines])
    if max_chars > 0 and len(text) > max_chars:
        cut_prefix = text[:max_chars]
        kept_lines = cut_prefix.count("\n") + (1 if cut_prefix and not cut_prefix.endswith("\n") else 0)
        omitted_by_chars = max(0, len(text.splitlines()) - kept_lines)
        omitted_lines += omitted_by_chars
        text = cut_prefix.rstrip()
    if omitted_lines > 0:
        text = f"{text}\n... (truncated: {omitted_lines} more line(s) omitted)"
    return text


def _filter_safe_rel_paths(paths: list[str] | None) -> list[str]:
    safe: list[str] = []
    if not isinstance(paths, list):
        return safe
    for raw in paths:
        if not isinstance(raw, str):
            continue
        p = raw.strip().replace("\\", "/")
        if not p or p.startswith("-") or p.startswith("/") or (len(p) >= 2 and p[1] == ":"):
            continue
        parts = [seg for seg in p.split("/") if seg]
        if not parts or any(seg == ".." for seg in parts):
            continue
        clean = "/".join(parts)
        if clean not in safe:
            safe.append(clean)
    return safe


def _parse_numstat_z(raw: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    tokens = raw.split("\0")
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if not token:
            continue
        parts = token.split("\t", 2)
        if len(parts) < 3:
            continue
        add_s, del_s, path = parts[0], parts[1], parts[2]
        old_path: str | None = None
        if path == "":
            old_path = tokens[i] if i < len(tokens) else ""
            path = tokens[i + 1] if i + 1 < len(tokens) else ""
            i += 2
        binary = add_s == "-" or del_s == "-"
        additions = None if binary or not add_s.isdigit() else int(add_s)
        deletions = None if binary or not del_s.isdigit() else int(del_s)
        if not path:
            continue
        entries.append({
            "path": path.replace("\\", "/"),
            "old_path": old_path.replace("\\", "/") if old_path else None,
            "additions": additions,
            "deletions": deletions,
            "binary": binary,
        })
    return entries


def _is_omitted_diff_path(path: str, *, binary: bool = False) -> bool:
    if binary:
        return True
    p = str(path or "").replace("\\", "/").lstrip("./").lower()
    if not p:
        return False
    segments = [seg for seg in p.split("/") if seg]
    base = segments[-1] if segments else p
    for idx, seg in enumerate(segments):
        if seg == "assets" and idx + 1 < len(segments) and segments[idx + 1] == "player":
            return True
    if "dist" in segments[:-1] or "build" in segments[:-1]:
        return True
    if p.startswith("dist/") or p.startswith("build/"):
        return True
    if base.endswith(".lock") or base in {"package-lock.json", "pnpm-lock.yaml", "uv.lock"}:
        return True
    return bool(base.endswith((".min.js", ".min.css", ".map")))


def _run_git_diff_output(repo: Path | str, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode == 0:
            return proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""
    return ""


def _numstat_label(entry: dict[str, Any]) -> str:
    if entry.get("binary"):
        return "二进制/不可计数"
    return f"+{entry.get('additions', 0)} -{entry.get('deletions', 0)}"


def get_scoped_git_diff(
    repo: Path | str,
    target_files: list[str] | None = None,
    *,
    max_bytes: int = 8192,
    max_lines: int = 200,
) -> str:
    """Return tracked diff with omitted-file summary first, then bounded source diff."""
    safe_targets = _filter_safe_rel_paths(target_files)
    scope: list[str] = ["--", *safe_targets] if safe_targets else []
    raw = _run_git_diff_output(repo, ["diff", "--no-color", "-U3", *scope]) if safe_targets else ""
    if not raw:
        raw = _run_git_diff_output(repo, ["diff", "--no-color", "-U3"])
        scope = []
    if not raw.strip():
        return ""
    numstat_raw = _run_git_diff_output(repo, ["diff", "--numstat", "-z", *scope])
    entries = _parse_numstat_z(numstat_raw)
    omitted: list[dict[str, Any]] = []
    omitted_paths: set[str] = set()
    for entry in entries:
        if _is_omitted_diff_path(entry["path"], binary=bool(entry.get("binary"))) or (
            entry.get("old_path") and _is_omitted_diff_path(entry["old_path"], binary=bool(entry.get("binary")))
        ):
            omitted.append(entry)
            omitted_paths.add(entry["path"])
            if entry.get("old_path"):
                omitted_paths.add(entry["old_path"])

    header_lines = [
        "[tracked diff only; untracked files are not included]",
        f"[omitted tracked files ({len(omitted)}); stats from git diff --numstat -z]",
    ]
    if omitted:
        for entry in omitted:
            display = entry["path"]
            if entry.get("old_path"):
                display = f"{entry['path']} (from {entry['old_path']})"
            header_lines.append(f"- {display} | {_numstat_label(entry)}")
    else:
        header_lines.append("- (none)")

    raw_lines = raw.rstrip("\n").splitlines()
    kept_sections: list[str] = []
    current: list[str] = []
    for line in raw_lines:
        if line.startswith("diff --git "):
            if current:
                kept_sections.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        kept_sections.append("\n".join(current))
    if omitted_paths:
        filtered_sections = []
        for section in kept_sections:
            first_line = section.split("\n", 1)[0]
            if any(p and p in first_line for p in omitted_paths):
                continue
            filtered_sections.append(section)
        kept_sections = filtered_sections
    source = "\n".join(kept_sections).rstrip()
    if source:
        orig_lines = source.splitlines()
        orig_bytes = len(source.encode("utf-8", errors="replace"))
        lines = orig_lines
        if max_lines > 0 and len(lines) > max_lines:
            lines = lines[:max_lines]
        text = "\n".join(lines)
        encoded = text.encode("utf-8", errors="replace")
        if max_bytes > 0 and len(encoded) > max_bytes:
            reserve = 96
            budget = max(64, max_bytes - reserve)
            text = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
        omitted_lines = max(0, len(orig_lines) - len(text.splitlines()))
        omitted_bytes = max(0, orig_bytes - len(text.encode("utf-8", errors="replace")))
        if omitted_lines > 0 or omitted_bytes > 0:
            text = (
                f"{text}\n... (truncated: {omitted_lines} line(s) / {omitted_bytes} byte(s) omitted; "
                "source body incomplete; omitted tracked files listed above)"
            )
        body = text
    else:
        body = "[no non-omitted tracked diff body]"
    return "\n".join(header_lines) + "\n\n" + body

def usage_log_path(repo: Path | str) -> Path:
    return team_dir(repo) / "usage.jsonl"


def append_usage_record(repo: Path | str, record: dict[str, Any]) -> Path:
    """Atomically append one JSONL token-usage record under the repo team lock."""
    target = usage_log_path(repo)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _board_lock(repo), open(target, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return target


def read_usage_records(repo: Path | str) -> list[dict[str, Any]]:
    """Read all valid JSON objects from .agent_team/usage.jsonl."""
    target = usage_log_path(repo)
    if not target.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def resolve_task_profile(
    cfg: dict[str, Any],
    role: str,
    tier: str | None = None,
    round_num: int = 1,
    overrides: dict[str, Any] | None = None,
    *,
    quality_revise_count: int | None = None,
    high_risk: bool = False,
) -> dict[str, Any]:
    """Resolve effective {role, preset, base_tier, tier, escalated, xhigh_escalated, model, effort, timeout, idle_timeout}."""
    active_preset = str(cfg.get("active_preset") or "auto")
    cfg_overrides = cfg.get("overrides") if isinstance(cfg.get("overrides"), dict) else {}
    default_idle = _parse_nonneg_int(cfg.get("idle_timeout"), 300)

    if role == "commander":
        base = cfg.get("commander") if isinstance(cfg.get("commander"), dict) else {}
        profile: dict[str, Any] = {
            "role": "commander",
            "preset": active_preset,
            "base_tier": "commander",
            "tier": "commander",
            "escalated": False,
            "xhigh_escalated": False,
            "model": str(base.get("model") or "").strip(),
            "effort": str(base.get("effort") or "").strip(),
            "timeout": _parse_nonneg_int(base.get("timeout"), 0),
            "idle_timeout": _parse_nonneg_int(base.get("idle_timeout"), default_idle),
        }
        _apply_profile_overrides(profile, cfg_overrides.get("commander"))
        _apply_profile_overrides(profile, overrides)
        return profile

    if role == "planner":
        cmd_base = cfg.get("commander") if isinstance(cfg.get("commander"), dict) else {}
        plan_base = cfg.get("planner") if isinstance(cfg.get("planner"), dict) else {}
        preset_def = (cfg.get("presets") or {}).get(active_preset) if isinstance(cfg.get("presets"), dict) else {}
        preset_routes = preset_def.get("model_routes") if isinstance(preset_def, dict) and isinstance(preset_def.get("model_routes"), dict) else {}
        route_planner = preset_routes.get("planner") if isinstance(preset_routes.get("planner"), dict) else {}
        raw_model = (
            str(route_planner.get("model") or "").strip()
            or str(plan_base.get("model") or "").strip()
            or str(cmd_base.get("model") or "").strip()
        )
        raw_effort = (
            str(route_planner.get("effort") or "").strip()
            or str(plan_base.get("effort") or "").strip()
            or str(cmd_base.get("effort") or "").strip()
        )
        raw_timeout = (
            route_planner.get("timeout")
            if "timeout" in route_planner
            else (plan_base.get("timeout") if "timeout" in plan_base else cmd_base.get("timeout", 0))
        )
        raw_idle = (
            route_planner.get("idle_timeout")
            if "idle_timeout" in route_planner
            else (plan_base.get("idle_timeout") if "idle_timeout" in plan_base else cmd_base.get("idle_timeout", default_idle))
        )
        profile = {
            "role": "planner",
            "preset": active_preset,
            "base_tier": "planner",
            "tier": "planner",
            "escalated": False,
            "xhigh_escalated": False,
            "model": raw_model,
            "effort": raw_effort,
            "timeout": _parse_nonneg_int(raw_timeout, 0),
            "idle_timeout": _parse_nonneg_int(raw_idle, default_idle),
        }
        _apply_profile_overrides(profile, cfg_overrides.get("commander"))
        _apply_profile_overrides(profile, cfg_overrides.get("planner"))
        _apply_profile_overrides(profile, overrides)
        return profile

    _validate_role(role)
    presets = cfg.get("presets") if isinstance(cfg.get("presets"), dict) else {}
    rule = presets.get(active_preset) if isinstance(presets.get(active_preset), dict) else {}
    default_tier = normalize_tier(rule.get("default_tier"), "standard")
    min_tier = normalize_tier(rule.get("min_tier"), "light")
    max_tier = normalize_tier(rule.get("max_tier"), "heavy")
    min_idx = VALID_TIERS.index(min_tier)
    max_idx = max(min_idx, VALID_TIERS.index(max_tier))
    heavy_idx = VALID_TIERS.index("heavy")

    if bool(rule.get("allow_dynamic_tier", True)):
        req_tier = normalize_tier(tier, default_tier)
    else:
        req_tier = default_tier

    base_idx = min(max(VALID_TIERS.index(req_tier), min_idx), max_idx)
    clamped_base = VALID_TIERS[base_idx]

    if quality_revise_count is None:
        revise_steps = max(0, int(round_num) - 1)
    else:
        revise_steps = max(0, int(quality_revise_count))

    eff_idx = base_idx
    if role == "review" and high_risk and max_idx >= heavy_idx:
        eff_idx = max(eff_idx, heavy_idx)
    if bool(rule.get("escalate_on_revise", False)) and revise_steps > 0:
        eff_idx = min(max(eff_idx, base_idx + revise_steps), max_idx)
    effective_tier = VALID_TIERS[eff_idx]

    tiers_map = cfg.get("tiers") if isinstance(cfg.get("tiers"), dict) else {}
    tier_entry = tiers_map.get(effective_tier) if isinstance(tiers_map.get(effective_tier), dict) else {}
    role_entry = tier_entry.get(role) if isinstance(tier_entry.get(role), dict) else {}

    xhigh_escalated = False
    preset_routes = rule.get("model_routes") if isinstance(rule.get("model_routes"), dict) else {}
    if (
        role == "review"
        and effective_tier == "heavy"
        and max_idx >= heavy_idx
        and (high_risk or revise_steps >= 2)
    ):
        heavy_routes = preset_routes.get("heavy") if isinstance(preset_routes.get("heavy"), dict) else {}
        route_xhigh = heavy_routes.get("review_xhigh") if isinstance(heavy_routes.get("review_xhigh"), dict) else {}
        xhigh_entry = tier_entry.get("review_xhigh") if isinstance(tier_entry.get("review_xhigh"), dict) else {}
        selected_entry = {
            "model": str(route_xhigh.get("model") or xhigh_entry.get("model") or "gemini-4-neon-xhigh").strip(),
            "effort": str(route_xhigh.get("effort") or xhigh_entry.get("effort") or "xhigh").strip(),
            "timeout": route_xhigh.get("timeout", xhigh_entry.get("timeout", role_entry.get("timeout", 0))),
            "idle_timeout": route_xhigh.get("idle_timeout", xhigh_entry.get("idle_timeout", role_entry.get("idle_timeout", default_idle))),
        }
        xhigh_escalated = True
    else:
        tier_routes = preset_routes.get(effective_tier) if isinstance(preset_routes.get(effective_tier), dict) else {}
        route_entry = tier_routes.get(role) if isinstance(tier_routes.get(role), dict) else None
        if route_entry is not None:
            selected_entry = {
                "model": str(route_entry.get("model") or role_entry.get("model") or "").strip(),
                "effort": str(route_entry.get("effort") or role_entry.get("effort") or "").strip(),
                "timeout": route_entry.get("timeout", role_entry.get("timeout", 0)),
                "idle_timeout": route_entry.get("idle_timeout", role_entry.get("idle_timeout", default_idle)),
            }
        else:
            selected_entry = role_entry

    profile = {
        "role": role,
        "preset": active_preset,
        "base_tier": clamped_base,
        "tier": effective_tier,
        "escalated": (effective_tier != clamped_base) or xhigh_escalated,
        "xhigh_escalated": xhigh_escalated,
        "model": str(selected_entry.get("model") or "").strip(),
        "effort": str(selected_entry.get("effort") or "").strip(),
        "timeout": _parse_nonneg_int(selected_entry.get("timeout"), 0),
        "idle_timeout": _parse_nonneg_int(selected_entry.get("idle_timeout"), default_idle),
    }
    _apply_profile_overrides(profile, cfg_overrides.get(role))
    _apply_profile_overrides(profile, overrides)
    return profile


def runtime_dir(repo: Path | str) -> Path:
    return team_dir(repo) / "runtime"


def worker_heartbeat_path(repo: Path | str, role: str) -> Path:
    return runtime_dir(repo) / f"{_validate_role(role)}_heartbeat.json"


def write_worker_heartbeat(repo: Path | str, role: str, data: dict) -> Path:
    target = worker_heartbeat_path(repo, role)
    atomic_write_json(target, data)
    return target


def read_worker_heartbeat(repo: Path | str, role: str) -> dict | None:
    return read_json(worker_heartbeat_path(repo, role), default=None)


def is_pid_alive(pid: Any) -> bool:
    """Return True if the given process ID appears alive (Windows-safe via OpenProcess)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok) and exit_code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def tasks_dir(repo: Path | str) -> Path:
    return team_dir(repo) / "tasks"


def reports_dir(repo: Path | str) -> Path:
    return team_dir(repo) / "reports"


def _validate_role(role: str) -> str:
    if role not in VALID_ROLES:
        raise ValueError(f"Unsupported role {role!r}; expected one of {VALID_ROLES}")
    return role


def task_path(repo: Path | str, role: str) -> Path:
    return tasks_dir(repo) / f"{_validate_role(role)}.json"


def report_path(repo: Path | str, role: str) -> Path:
    return reports_dir(repo) / f"{_validate_role(role)}.json"


def atomic_write_text(path: Path | str, content: str, encoding: str = "utf-8") -> None:
    """Atomically write text using a sibling .tmp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = target.parent / tmp_name
    try:
        with open(tmp_path, "w", encoding=encoding, newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        last_exc: Exception | None = None
        for attempt in range(_REPLACE_RETRIES):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < _REPLACE_RETRIES:
                    time.sleep(_REPLACE_DELAY_SEC)
        if last_exc is not None:
            raise last_exc
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Path | str, data: dict) -> None:
    """Atomically serialize a JSON object with UTF-8 encoding."""
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload, encoding="utf-8")


def live_status_path(repo: Path | str) -> Path:
    return team_dir(repo) / "live_status.json"


def sanitize_detail_target(value: Any, *, kind: str | None = None, max_len: int = _LIVE_STATUS_MAX_DETAIL) -> str:
    """Return a bounded, secret-free observable target: relative path/basename or command head."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    if kind is None:
        kind = "command" if any(ch.isspace() for ch in raw) else "path"
    if kind == "command":
        head = raw.split()[0] if raw.split() else ""
        head = head.strip("\"'`")
        if "=" in head:
            key, _, _ = head.partition("=")
            head = f"{key}=[REDACTED]"
        if "\\" in head or "/" in head:
            head = head.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        cleaned = "".join(ch for ch in head if ch.isprintable())
        return cleaned[:max_len] if len(cleaned) <= max_len else "..." + cleaned[-(max_len - 3) :]
    normalized = raw.replace("\\", "/")
    parts = [seg for seg in normalized.split("/") if seg and seg != "."]
    if len(normalized) >= 2 and normalized[1] == ":":
        parts = parts[1:] if parts and parts[0].endswith(":") else parts
    if parts and parts[0].endswith(":"):
        parts = parts[1:]
    if any(seg == ".." for seg in parts) or normalized.startswith("/"):
        base = parts[-1] if parts else ""
        rel = base
    else:
        rel = "/".join(parts)
    if not rel:
        return ""
    cleaned = "".join(ch for ch in rel if ch.isprintable())
    if len(cleaned) <= max_len:
        return cleaned
    base = cleaned.rsplit("/", 1)[-1]
    if len(base) <= max_len:
        return base
    return "..." + base[-(max_len - 3) :]


def maybe_set_terminal_title(title: str) -> None:
    """Emit ANSI OSC 0 title only when attached to a TTY; otherwise stay silent."""
    try:
        if not sys.stdout.isatty():
            return
        safe = " ".join(str(title or "").split())[:80]
        if not safe:
            return
        sys.stdout.write(f"\x1b]0;{safe}\x07")
        sys.stdout.flush()
    except Exception:
        pass


def describe_activity(activity: str, detail_target: str = "") -> str:
    """Map observable runner activity to concise Chinese status text."""
    act = str(activity or "").strip()
    detail = str(detail_target or "").strip()
    if act in ("", "thinking"):
        return "等待模型响应"
    if act == "streaming":
        return "模型正在输出响应"
    if act == "verify_gate":
        return "正在运行本地测试门禁"
    if act in ("idle", "waiting"):
        return "等待任务"
    if act == "waiting_human":
        return "等待人工确认"
    if act.startswith("tool_result:"):
        name = act.split(":", 1)[1] or "tool"
        return f"工具 {name} 已返回"
    if act.startswith("tool:"):
        name = act.split(":", 1)[1] or "tool"
        return f"正在执行工具 {name}" + (f" {detail}" if detail else "")
    return f"状态更新：{act[:60]}"


def _live_elapsed_sec(started_at: Any) -> int:
    if not isinstance(started_at, str) or not started_at.strip():
        return 0
    try:
        dt = datetime.fromisoformat(started_at.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    except Exception:
        return 0


def session_settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve runtime warm-session configuration with safe legacy defaults."""
    data = cfg if isinstance(cfg, dict) else {}
    mode = str(data.get("session_mode") or "legacy").strip().lower()
    if mode not in ("legacy", "stream_json"):
        mode = "legacy"
    raw_backoff = data.get("stream_json_connect_backoff_sec", 0.2)
    try:
        backoff_sec = 0.2 if isinstance(raw_backoff, bool) else max(0.0, float(raw_backoff))
    except (TypeError, ValueError):
        backoff_sec = 0.2
    return {
        "session_mode": mode,
        "warm_ttl_sec": _parse_nonneg_int(data.get("stream_json_warm_ttl_sec"), 90),
        "max_context_tokens": _parse_nonneg_int(data.get("stream_json_max_context_tokens"), 80000),
        "max_turns": _parse_nonneg_int(data.get("stream_json_max_turns"), 12),
        "connect_retries": _parse_nonneg_int(data.get("stream_json_connect_retries"), 2),
        "connect_backoff_sec": backoff_sec,
    }


def hygiene_gate_settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve optional hygiene_gate settings with safe backward-compatible defaults."""
    data = cfg if isinstance(cfg, dict) else {}
    raw = data.get("hygiene_gate")
    if isinstance(raw, bool):
        return {
            "enabled": raw,
            "changed_files_only": True,
            "ruff_select": "F,SIM",
            "vulture_min_confidence": 80,
            "timeout_sec": 30,
        }
    hg = raw if isinstance(raw, dict) else {}
    enabled = bool(hg.get("enabled", True))
    changed_only = bool(hg.get("changed_files_only", True))
    raw_select = hg.get("ruff_select")
    ruff_select = raw_select.strip() if isinstance(raw_select, str) and raw_select.strip() else "F,SIM"
    raw_conf = hg.get("vulture_min_confidence", 80)
    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
        min_conf = max(0, min(100, int(raw_conf)))
    else:
        min_conf = 80
    timeout_sec = _parse_nonneg_int(hg.get("timeout_sec"), 30)
    if timeout_sec <= 0:
        timeout_sec = 30
    return {
        "enabled": enabled,
        "changed_files_only": changed_only,
        "ruff_select": ruff_select,
        "vulture_min_confidence": min_conf,
        "timeout_sec": timeout_sec,
    }


def _tmp_usage_delta(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in sorted(set(prev) | set(curr)):
        pval = prev.get(key, 0)
        cval = curr.get(key, 0)
        if isinstance(pval, bool) or isinstance(cval, bool):
            continue
        if not isinstance(pval, (int, float)) or not isinstance(cval, (int, float)):
            continue
        diff = cval - pval
        out[key] = round(diff, 6) if isinstance(diff, float) else int(diff)
    return out


def compute_turn_delta(
    prev_result: dict[str, Any] | None,
    curr_result: dict[str, Any] | None,
) -> dict[str, Any]:
    """Subtract cumulative result counters/usage to get the true single-turn delta."""
    prev = prev_result if isinstance(prev_result, dict) else {}
    curr = curr_result if isinstance(curr_result, dict) else {}

    def _num(container: dict[str, Any], keys: tuple[str, ...]) -> float | int:
        for key in keys:
            val = container.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return val
        return 0

    prev_turns = _num(prev, ("num_turns", "turns"))
    curr_turns = _num(curr, ("num_turns", "turns"))
    prev_dur = _num(prev, ("duration", "duration_seconds"))
    curr_dur = _num(curr, ("duration", "duration_seconds"))
    turns_delta = curr_turns - prev_turns
    if isinstance(turns_delta, float) and turns_delta.is_integer():
        turns_delta = int(turns_delta)
    dur_delta = (
        round(float(curr_dur) - float(prev_dur), 6)
        if isinstance(curr_dur, float) or isinstance(prev_dur, float)
        else curr_dur - prev_dur
    )
    prev_usage = prev.get("usage") if isinstance(prev.get("usage"), dict) else {}
    curr_usage = curr.get("usage") if isinstance(curr.get("usage"), dict) else {}
    return {
        "num_turns": turns_delta,
        "duration": dur_delta,
        "usage": _tmp_usage_delta(prev_usage, curr_usage),
    }


def recorded_usage_totals(records: list[dict[str, Any]]) -> dict[str, Any]:
    calls = fresh = cache = 0
    for rec in records:
        if not isinstance(rec, dict):
            continue
        calls += _parse_nonneg_int(rec.get("calls"), 0)
        fresh += _parse_nonneg_int(rec.get("fresh_in"), 0)
        cache += _parse_nonneg_int(rec.get("cache_read"), 0)
    denom = fresh + cache
    hit_pct = round(cache / denom * 100.0, 1) if denom > 0 else 0.0
    return {"calls": calls, "fresh_in": fresh, "cache_hit_pct": hit_pct}


def read_live_status(repo: Path | str) -> dict | None:
    data = read_json(live_status_path(repo), default=None)
    return data if isinstance(data, dict) else None


def _format_live_board_lines(status: dict[str, Any]) -> list[str]:
    events = status.get("last_events") if isinstance(status.get("last_events"), list) else []
    event_text = "; ".join(str(e)[:60] for e in events[:3]) or "-"
    elapsed = _parse_nonneg_int(status.get("step_elapsed_sec"), 0)
    cum_calls = _parse_nonneg_int(status.get("cum_recorded_calls"), 0)
    cum_fresh = _parse_nonneg_int(status.get("cum_recorded_fresh_in"), 0)
    hit = status.get("cum_recorded_cache_hit_pct")
    hit_text = f"{hit}%" if isinstance(hit, (int, float)) and not isinstance(hit, bool) else "0%"
    target = str(status.get("detail_target") or "") or "-"
    return [
        f"- 状态：{str(status.get('human_action') or '')}（{str(status.get('state_source') or '')}）",
        f"- 阶段/任务：{str(status.get('phase') or '-')} / {str(status.get('task_id') or '-')}（{str(status.get('phase_progress') or '-')}）",
        f"- 角色/模型：{str(status.get('role') or '-')} / {str(status.get('model') or '-')}",
        f"- 目标：{target}；步骤已耗时 {elapsed}s",
        f"- 心跳：{str(status.get('heartbeat_at') or '-')}",
        f"- 已记录用量：calls={cum_calls} fresh_in={cum_fresh} cache_hit={hit_text}",
        f"- 最近事件：{event_text}",
    ]


def update_board_live_status(repo: Path | str, status: dict[str, Any]) -> None:
    """Replace or insert the top ## Live Status block under the existing board lock."""
    board = board_path(repo)
    block = "## Live Status\n" + "\n".join(_format_live_board_lines(status)[:7]) + "\n"
    with _board_lock(repo):
        existing = ""
        if board.exists():
            try:
                existing = board.read_text(encoding="utf-8", errors="replace")
            except OSError:
                existing = ""
        has_header = existing.startswith(BOARD_HEADER.rstrip("\n"))
        body = existing
        if has_header:
            first_nl = existing.find("\n")
            if first_nl >= 0:
                body = existing[first_nl + 1 :]
            if body.startswith("\n"):
                body = body[1:]
        lines = body.splitlines()
        history: list[str] = []
        i = 0
        while i < len(lines):
            if lines[i].strip() == "## Live Status":
                i += 1
                while i < len(lines):
                    lines[i].strip()
                    if lines[i].startswith("## ") or lines[i].startswith("# ") or lines[i].startswith("- ["):
                        break
                    i += 1
                while i < len(lines) and not lines[i].strip():
                    i += 1
                continue
            history.append(lines[i])
            i += 1
        history_text = "\n".join(history).strip("\n")
        out = BOARD_HEADER + block
        if history_text:
            out += "\n" + history_text + "\n"
        atomic_write_text(board, out, encoding="utf-8")


def write_live_status(repo: Path | str, status: dict[str, Any], *, update_board: bool = True) -> Path:
    normalized = {
        "phase": str(status.get("phase") or ""),
        "phase_progress": str(status.get("phase_progress") or ""),
        "task_id": str(status.get("task_id") or ""),
        "role": str(status.get("role") or ""),
        "model": str(status.get("model") or ""),
        "state_source": str(status.get("state_source") or "orchestrator_inferred"),
        "human_action": str(status.get("human_action") or "等待任务"),
        "detail_target": sanitize_detail_target(status.get("detail_target")),
        "step_started_at": str(status.get("step_started_at") or utc_now_iso()),
        "step_elapsed_sec": _parse_nonneg_int(status.get("step_elapsed_sec"), 0),
        "heartbeat_at": str(status.get("heartbeat_at") or utc_now_iso()),
        "cum_recorded_calls": _parse_nonneg_int(status.get("cum_recorded_calls"), 0),
        "cum_recorded_fresh_in": _parse_nonneg_int(status.get("cum_recorded_fresh_in"), 0),
        "cum_recorded_cache_hit_pct": float(status.get("cum_recorded_cache_hit_pct") or 0.0),
        "last_events": [
            str(e)[:120]
            for e in (status.get("last_events") if isinstance(status.get("last_events"), list) else [])[-_LIVE_STATUS_MAX_EVENTS:]
        ],
    }
    if normalized["state_source"] not in VALID_STATE_SOURCES:
        normalized["state_source"] = "orchestrator_inferred"
    target = live_status_path(repo)
    atomic_write_json(target, normalized)
    if update_board:
        update_board_live_status(repo, normalized)
    return target


def update_live_status(repo: Path | str, **fields: Any) -> Path:
    existing = read_live_status(repo) or {}
    event = fields.pop("event", None)
    now_iso = utc_now_iso()
    merged = dict(existing)
    merged.update(fields)
    if not isinstance(merged.get("last_events"), list):
        merged["last_events"] = list(existing.get("last_events") or [])
    if event:
        merged["last_events"] = [*merged["last_events"], str(event)[:120]][-_LIVE_STATUS_MAX_EVENTS:]
    if "step_started_at" not in fields and not existing.get("step_started_at"):
        merged["step_started_at"] = now_iso
    if "step_elapsed_sec" not in fields:
        merged["step_elapsed_sec"] = _live_elapsed_sec(merged.get("step_started_at"))
    merged["heartbeat_at"] = str(fields.get("heartbeat_at") or now_iso)
    if "state_source" not in fields and not existing.get("state_source"):
        merged["state_source"] = "orchestrator_inferred"
    if "human_action" not in fields and not existing.get("human_action"):
        merged["human_action"] = "等待任务"
    if not any(k in fields for k in ("cum_recorded_calls", "cum_recorded_fresh_in", "cum_recorded_cache_hit_pct")):
        totals = recorded_usage_totals(read_usage_records(repo))
        merged["cum_recorded_calls"] = totals["calls"]
        merged["cum_recorded_fresh_in"] = totals["fresh_in"]
        merged["cum_recorded_cache_hit_pct"] = totals["cache_hit_pct"]
    return write_live_status(repo, merged)


def read_json(path: Path | str, default: dict | None = None) -> dict | None:
    """Read a JSON object with brief retries for concurrent Windows IO."""
    target = Path(path)
    if not target.exists():
        return default
    for attempt in range(4):
        try:
            with open(target, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict):
                return parsed
            return default
        except FileNotFoundError:
            return default
        except (PermissionError, json.JSONDecodeError):
            if attempt + 1 < 4:
                time.sleep(0.03)
    return default


def _resolve_git_dir(repo_path: Path) -> Path | None:
    dot_git = repo_path / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if raw.lower().startswith("gitdir:"):
            target = raw.split(":", 1)[1].strip()
            git_dir = Path(target)
            if not git_dir.is_absolute():
                git_dir = (repo_path / git_dir).resolve()
            if git_dir.exists():
                return git_dir
    return None


def ensure_git_exclude(repo: Path | str) -> Path | None:
    """Add .agent_team/ to .git/info/exclude without touching .gitignore."""
    git_dir = _resolve_git_dir(Path(repo))
    if git_dir is None:
        return None
    exclude_file = git_dir / "info" / "exclude"
    existing = ""
    if exclude_file.exists():
        existing = exclude_file.read_text(encoding="utf-8", errors="replace")
    entries = {line.strip() for line in existing.splitlines()}
    if f"{TEAM_DIR_NAME}/" in entries or TEAM_DIR_NAME in entries:
        return exclude_file
    prefix = existing
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    updated = f"{prefix}{TEAM_DIR_NAME}/\n"
    atomic_write_text(exclude_file, updated, encoding="utf-8")
    return exclude_file


def ensure_team_layout(repo: Path | str) -> Path:
    """Ensure <repo>/.agent_team/ layout exists and is excluded from git."""
    root = team_dir(repo)
    tasks_dir(repo).mkdir(parents=True, exist_ok=True)
    reports_dir(repo).mkdir(parents=True, exist_ok=True)
    runtime_dir(repo).mkdir(parents=True, exist_ok=True)
    board = board_path(repo)
    if not board.exists():
        atomic_write_text(board, BOARD_HEADER, encoding="utf-8")
    inbox = inbox_path(repo)
    if not inbox.exists():
        atomic_write_text(inbox, "", encoding="utf-8")
    ensure_git_exclude(repo)
    return root


def load_state(repo: Path | str) -> dict:
    data = read_json(state_path(repo), default={})
    return data if isinstance(data, dict) else {}


def downgrade_preset_for_quota(
    cfg: dict[str, Any],
    target_preset: str = "eco",
) -> tuple[bool, str, str]:
    """Deterministically downgrade cfg['active_preset'] to a lower-quota preset.

    Idempotent: returns (changed, prev_preset, new_preset). Never upgrades.
    """
    rank = {"heavy": 4, "balanced": 3, "auto": 2, "eco": 1, "economy": 0}
    presets = cfg.get("presets") if isinstance(cfg.get("presets"), dict) else {}
    prev = str(cfg.get("active_preset") or "auto").strip().lower()
    req = str(target_preset or "eco").strip().lower()
    if req not in presets:
        req = "economy" if "economy" in presets else req
    if req not in presets or prev == req:
        return (False, prev, prev)
    if rank.get(prev, 2) <= rank.get(req, 1):
        return (False, prev, prev)
    cfg["active_preset"] = req
    return (True, prev, req)


def save_state(repo: Path | str, state: dict) -> Path:
    target = state_path(repo)
    with _file_lock(team_dir(repo) / ".state.lock"):
        atomic_write_json(target, state)
    return target


def write_task(repo: Path | str, role: str, task: dict) -> Path:
    target = task_path(repo, role)
    atomic_write_json(target, task)
    return target


def read_task(repo: Path | str, role: str) -> dict | None:
    return read_json(task_path(repo, role), default=None)


def write_report(repo: Path | str, role: str, report: dict) -> Path:
    target = report_path(repo, role)
    atomic_write_json(target, report)
    return target


def read_report(repo: Path | str, role: str) -> dict | None:
    return read_json(report_path(repo, role), default=None)


def write_final_report(repo: Path | str, content: str) -> Path:
    target = final_report_path(repo)
    atomic_write_text(target, content, encoding="utf-8")
    return target


def read_final_report(repo: Path | str, max_lines: int = 200) -> tuple[str | None, int]:
    """Return (text_or_none, total_line_count) for .agent_team/FINAL_REPORT.md."""
    target = final_report_path(repo)
    if not target.is_file():
        return (None, 0)
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    if max_lines > 0 and total > max_lines:
        body = "\n".join(lines[:max_lines])
        return (f"{body}\n[truncated: showing first {max_lines}/{total} lines]", total)
    return ("\n".join(lines), total)


@contextmanager
def _file_lock(lock_file: Path, timeout: float = 3.0):
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while time.monotonic() < deadline:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock_file.stat().st_mtime > 10.0:
                    lock_file.unlink()
                    continue
            except OSError:
                pass
            time.sleep(0.02)
    try:
        yield
    finally:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
            with suppress(OSError):
                lock_file.unlink()


@contextmanager
def _board_lock(repo: Path | str, timeout: float = 3.0):
    with _file_lock(team_dir(repo) / ".board.lock", timeout=timeout):
        yield


def append_board(repo: Path | str, speaker: str, message: str) -> None:
    """Append a timestamped markdown entry to .agent_team/board.md atomically."""
    clean_msg = " ".join(line.strip() for line in message.strip().splitlines() if line.strip())
    entry = f"- [{utc_now_iso()}] **[{speaker}]** {clean_msg}\n"
    board = board_path(repo)
    with _board_lock(repo):
        existing = BOARD_HEADER
        if board.exists():
            try:
                existing = board.read_text(encoding="utf-8", errors="replace")
            except OSError:
                existing = BOARD_HEADER
        if existing and not existing.endswith("\n"):
            existing += "\n"
        atomic_write_text(board, existing + entry, encoding="utf-8")


def consume_inbox_human(repo: Path | str) -> str:
    """Read and clear actionable lines from .agent_team/inbox_human.md."""
    inbox = inbox_path(repo)
    if not inbox.exists():
        return ""
    try:
        raw = inbox.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    actionable = [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not actionable:
        return ""
    atomic_write_text(inbox, "", encoding="utf-8")
    return "\n".join(actionable)
