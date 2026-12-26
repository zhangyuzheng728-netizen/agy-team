"""Plan-mode orchestrator driving code and review workers via .agent_team files."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

from agy_runner import WarmStreamSession, run_agy
import protocol
import usage_report
import web_advisor
import worker

COMMANDER_MODE = "plan"
DEFAULT_SINGLE_MAX_TASKS = 3
VALID_REVIEW_POLICIES = ("per_task", "milestone", "phase_end")


def resolve_single_max_tasks(team_cfg: dict | None) -> int:
    cfg = team_cfg if isinstance(team_cfg, dict) else {}
    val = protocol._parse_nonneg_int(cfg.get("single_max_tasks"), DEFAULT_SINGLE_MAX_TASKS)
    return val if val > 0 else DEFAULT_SINGLE_MAX_TASKS


def resolve_review_policy(team_cfg: dict | None, phase_mode: str) -> str:
    cfg = team_cfg if isinstance(team_cfg, dict) else {}
    mode = str(phase_mode or "").strip().lower()
    if mode == "single":
        raw = str(cfg.get("review_policy_single") or "phase_end").strip().lower()
        return raw if raw in VALID_REVIEW_POLICIES else "phase_end"
    raw = str(cfg.get("review_policy_blueprint") or "milestone").strip().lower()
    return raw if raw in VALID_REVIEW_POLICIES else "milestone"


def resolve_inline_diff_max_bytes(team_cfg: dict | None) -> int:
    cfg = team_cfg if isinstance(team_cfg, dict) else {}
    val = protocol._parse_nonneg_int(cfg.get("inline_diff_max_bytes"), worker.DEFAULT_INLINE_DIFF_MAX_BYTES)
    return val if val > 0 else worker.DEFAULT_INLINE_DIFF_MAX_BYTES


def _resolve_light_profile(active_cfg: dict, role: str, fallback: dict, overrides: dict | None = None) -> dict:
    try:
        prof = protocol.resolve_task_profile(active_cfg, role, tier="light", round_num=1, overrides=overrides)
        prof["session_mode"] = protocol.session_settings(active_cfg)["session_mode"]
        return prof
    except Exception:
        return dict(fallback)


def _maybe_run_web_planning_advisor(
    repo: Path,
    state: dict,
    active_cfg: dict,
    goal_text: str,
    recon_text: str,
    *,
    stage: str = "planning",
    timeout_sec: int | None = None,
) -> tuple[str, bool]:
    adv_cfg = web_advisor.resolve_web_advisor_config(active_cfg)
    if not adv_cfg["enabled"] or not adv_cfg["web_self_critique_planning"]:
        return ("", False)
    eff_timeout = timeout_sec or web_advisor.resolve_stage_timeout(adv_cfg, stage="plan")
    draft_prompt = f"{recon_text}\n\nGOAL / SCOPE:\n{goal_text}"
    res = web_advisor.run_web_self_critique(
        draft_prompt,
        cfg=adv_cfg,
        repo=repo,
        stage=stage,
        timeout_sec=eff_timeout,
    )
    if res.get("available") and res.get("plan_text"):
        if res.get("chat_url"):
            state["web_advisor_chat_url"] = str(res["chat_url"])
            protocol.save_state(repo, state)
        protocol.append_board(
            repo,
            "commander",
            f"[WEB_ADVISOR:PLAN] stage={stage} model={res.get('active_model') or 'auto'} chat_url={res.get('chat_url') or 'none'}",
        )
        return (str(res["plan_text"]), True)
    protocol.append_board(
        repo,
        "commander",
        f"[WEB_ADVISOR:FALLBACK] stage={stage} status={res.get('status')} fallback={adv_cfg['fallback_on_unavailable']}",
    )
    return ("", False)


def _maybe_run_web_rework_advisor(
    repo: Path,
    state: dict,
    task: dict,
    active_cfg: dict,
    err_or_feedback: str,
    code_report: dict | None,
    *,
    stage: str,
    timeout_sec: int | None = None,
) -> tuple[str, bool]:
    adv_cfg = web_advisor.resolve_web_advisor_config(active_cfg)
    if not adv_cfg["enabled"] or not adv_cfg["prefer_web_before_cli_escalation"]:
        return ("", False)
    eff_timeout = timeout_sec or web_advisor.resolve_stage_timeout(adv_cfg, stage="pre_escalation")
    inline_max = resolve_inline_diff_max_bytes(active_cfg)
    diff_block = ""
    if isinstance(code_report, dict):
        diff_ctx = worker.build_review_diff_context(
            repo,
            git_diff=str(code_report.get("task_diff") or ""),
            diff_file=code_report.get("diff_file"),
            files_changed=_extract_changed_files_from_code_report(code_report),
            inline_diff_max_bytes=inline_max,
            fallback_diff_name=f"{task.get('id', 'TASK')}-rework",
        )
        diff_block = diff_ctx.get("prompt_block") or ""
    prompt_parts = [
        f"Task {task.get('id')}: {task.get('title', '')}",
        f"Failure / review feedback:\n{err_or_feedback[:2500]}",
    ]
    if diff_block:
        prompt_parts.append(diff_block[:inline_max])
    prompt_parts.append(
        "Diagnose the root cause concisely and give a minimal, concrete fix plan grounded ONLY in the diff and error above."
    )
    task_chat_url = str(task.get("web_chat_url") or state.get("web_advisor_chat_url") or "") or None
    res = web_advisor.ask_web(
        "\n\n".join(prompt_parts),
        new_chat=(task_chat_url is None),
        chat_url=task_chat_url,
        cfg=adv_cfg,
        repo=repo,
        stage=stage,
        timeout_sec=eff_timeout,
    )
    if res.get("available") and res.get("text"):
        if res.get("chat_url"):
            task["web_chat_url"] = str(res["chat_url"])
            protocol.save_state(repo, state)
        protocol.append_board(
            repo,
            "commander",
            f"[WEB_ADVISOR:REWORK] stage={stage} model={res.get('active_model') or 'auto'} deferring CLI escalation",
        )
        return (str(res["text"]), True)
    protocol.append_board(
        repo,
        "commander",
        f"[WEB_ADVISOR:FALLBACK] stage={stage} status={res.get('status')} fallback={adv_cfg['fallback_on_unavailable']}",
    )
    return ("", False)


def _maybe_run_web_pre_review(
    repo: Path,
    state: dict,
    active_cfg: dict,
    title: str,
    requirements: str,
    diff_prompt_block: str,
    *,
    stage: str,
    chat_url: str | None = None,
    timeout_sec: int | None = None,
) -> tuple[str, bool]:
    adv_cfg = web_advisor.resolve_web_advisor_config(active_cfg)
    if not adv_cfg["enabled"] or not adv_cfg["web_pre_review"]:
        return ("", False)
    eff_timeout = timeout_sec or web_advisor.resolve_stage_timeout(adv_cfg, stage="pre_review")
    inline_max = resolve_inline_diff_max_bytes(active_cfg)
    prompt = (
        f"Pre-review task: {title}\n\n"
        f"Requirements / Acceptance:\n{requirements[:2000]}\n\n"
        f"Diff Context:\n{(diff_prompt_block or '(no diff)')[:inline_max]}\n\n"
        "Perform a deep logic, edge-case, and requirement-coverage pre-review. "
        "List concrete bugs, regressions, or missing checks concisely (or state NO_ISSUES_FOUND). "
        "Do not invent files or test results not shown above."
    )
    res = web_advisor.ask_web(
        prompt,
        new_chat=(not bool(chat_url)),
        chat_url=chat_url,
        cfg=adv_cfg,
        repo=repo,
        stage=stage,
        timeout_sec=eff_timeout,
    )
    if res.get("available") and res.get("text"):
        protocol.append_board(
            repo,
            "commander",
            f"[WEB_ADVISOR:PRE_REVIEW] stage={stage} model={res.get('active_model') or 'auto'}",
        )
        return (str(res["text"]), True)
    protocol.append_board(
        repo,
        "commander",
        f"[WEB_ADVISOR:FALLBACK] stage={stage} status={res.get('status')} fallback={adv_cfg['fallback_on_unavailable']}",
    )
    return ("", False)

CONCISE_SYNC_TEST_POLICY = (
    "TEST EXECUTION POLICY: Run targeted tests and static checks synchronously with concise output "
    "(e.g. pytest -q --tb=short, vitest run); NEVER send ordinary test runs to background or poll them with manage_task."
)
DIFF_FIRST_REVIEW_POLICY = (
    "DIFF-FIRST POLICY: Inspect the git diff, directly affected files, and the Code worker's passing test output first; "
    "avoid reading unrelated files or re-running passing full suites unless diff evidence is incomplete."
)
CODE_ANTI_BLOAT_POLICY = (
    "ANTI-BLOAT POLICY (mandatory):\n"
    "- Simplicity first: no speculative abstractions, generic factories, empty interfaces, or unused config flags.\n"
    "- No single-use wrappers: inline one-off pass-through helpers; prefer deleting/updating old logic over compatibility shells.\n"
    "- Surgical diff & zero dead code: edit only task-scoped files and remove any unused imports, variables, unreachable branches, or orphan code you introduce."
)
REVIEW_ANTI_BLOAT_VETO_POLICY = (
    "ANTI-BLOAT HARD VETO (REJECT -> VERDICT: REVISE):\n"
    "- You MUST REJECT and return `VERDICT: REVISE` for rewrite if the diff introduces ANY of:\n"
    "  (1) newly added uncalled/dead code, unused imports/variables, or unreachable branches;\n"
    "  (2) speculative abstractions, generic factories, or future-proofing flags beyond the Goal;\n"
    "  (3) meaningless single-use pass-through wrappers or compatibility shells without an explicit requirement;\n"
    "  (4) unrelated file edits or formatting churn outside task scope."
)
_SECURITY_RISK_EN_RE = re.compile(
    r"\b(?:oidc|oauth|jwt|csrf|xss|sqli|sql\s+injection|rls|rbac|crypto|session\s+cookie|rate\s+limit|auth|security)\b",
    re.IGNORECASE,
)
_SECURITY_RISK_ZH_TOKENS = ("认证", "鉴权", "权限", "加密", "安全", "限流", "回调原子锁")
_SECURITY_CLAUSE_SPLIT_RE = re.compile(r"[\r\n。！？!?;；]+|\.(?=\s|$)")
_READONLY_PREFIX_RE = re.compile(
    r"(?:"
    r"\bverify\s+(?:zero|no)\s+(?:unintended\s+)?(?:edits?|changes?|modifications?)\b"
    r"|\bzero\s+(?:unintended\s+)?(?:edits?|changes?|modifications?)\b"
    r"|\bno\s+(?:unintended\s+)?(?:edits?|changes?|modifications?)\b"
    r"|\b(?:do\s+not|don't|must\s+not|never|avoid)\s+(?:modify|edit|change|touch|alter|break)\b"
    r"|\b(?:preserve|retain|keep|leave)\s+(?:existing\s+)?"
    r"|\bread[\s-]?only\b"
    r"|\buntouched\b"
    r"|严禁修改|严禁改动|严禁触碰|禁止修改|禁止改动|不得修改|不得改动|不改动|不修改|不要修改"
    r"|保持不变|零改动|核对未修改|确认未修改|严格保留|保留现有|只读"
    r")",
    re.IGNORECASE,
)
_READONLY_SUFFIX_RE = re.compile(
    r"(?:\b(?:unchanged|untouched|read[\s-]?only|intact)\b|保持不变|未修改|零改动)",
    re.IGNORECASE,
)
_SECURITY_MODIFY_VERB_RE = re.compile(
    r"(?:\b(?:fix|harden|modify|update|refactor|implement|change|add|rewrite|patch|enforce)\b"
    r"|修复|加固|修改|改动|重构|实现|新增|完善)",
    re.IGNORECASE,
)
_SECURITY_FILE_RE = re.compile(
    r"(?:^|/|_|-)(?:auth|oidc|oauth|jwt|csrf|session|cookie|admin_guard|security|rbac|rls|crypto|rate_?limit|login|token|permission)(?:[._/-]|$)",
    re.IGNORECASE,
)

RECON_EXCLUDE_DIRS = {
    ".git",
    ".agent_team",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    ".tox",
}
RECON_CONFIG_FILES = (
    "pyproject.toml",
    "package.json",
    "pytest.ini",
    "setup.cfg",
    "setup.py",
    "Makefile",
    "Cargo.toml",
    "go.mod",
    "tsconfig.json",
    "tox.ini",
    "requirements.txt",
    "Dockerfile",
    "docker-compose.yml",
)

HIGH_RISK_PATTERNS = [
    ("git push", re.compile(r"\bgit\s+push\b", re.IGNORECASE)),
    ("rm -rf", re.compile(r"\brm\s+-rf\b", re.IGNORECASE)),
    ("删库", re.compile(r"删库")),
    ("drop database", re.compile(r"\bdrop\s+database\b", re.IGNORECASE)),
    ("drop table", re.compile(r"\bdrop\s+table\b", re.IGNORECASE)),
    ("truncate table", re.compile(r"\btruncate\s+table\b", re.IGNORECASE)),
    ("git reset --hard", re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE)),
    ("git clean -fd", re.compile(r"\bgit\s+clean\s+-fd\b", re.IGNORECASE)),
]

PLAN_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "instructions": {"type": "string"},
                    "acceptance": {"type": "string"},
                    "tier": {"type": "string", "enum": ["light", "standard", "heavy"]},
                    "tier_reason": {"type": "string"},
                    "target_files": {"type": "array", "items": {"type": "string"}},
                    "verify_cmds": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "title", "instructions"],
            },
        }
    },
    "required": ["tasks"],
}

_PAUSE_PREFIX_RE = re.compile(r"^(PAUSE|STOP)\b", re.IGNORECASE)
_CONTROL_CMD_RE = re.compile(
    r"^(APPROVE|RESUME|SKIP|ABORT)\b(?:[\s:：\-]*(.*))?$",
    re.IGNORECASE,
)
_BLUEPRINT_CMD_RE = re.compile(
    r"^(APPROVE|REVISE|ABORT)\b(?:[\s:：\-]*(.*))?$",
    re.IGNORECASE,
)

RESEARCH_AND_BENCHMARK_POLICY = (
    "RESEARCH & BENCHMARK POLICY:\n"
    "- Whenever technical approaches, library APIs, or frontend UI/UX styling are unspecified, "
    "NEVER guess APIs or emit boilerplate templates.\n"
    "- Prioritize available tools/search to consult official documentation, mature GitHub practices, "
    "or top industry benchmarks (e.g. Apple Design / HIG, Linear, Vercel for visual hierarchy, "
    "whitespace, typography, and motion consistency).\n"
    "- Distill concrete conventions consistently across the entire project and record key trade-offs "
    "and benchmark references in BLUEPRINT.md."
)

BLUEPRINT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "blueprint_markdown": {"type": "string"},
        "phases": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "scope": {"type": "string"},
                    "interfaces": {"type": "string"},
                    "verification": {"type": "string"},
                    "tier": {"type": "string", "enum": ["light", "standard", "heavy"]},
                },
                "required": ["id", "title", "scope"],
            },
        },
    },
    "required": ["phases"],
}
_CLAUSE_BREAK_RE = re.compile(r"[\r\n。！？.!?;；]")
_CONTRAST_RE = re.compile(
    r"(?:但是|但|而是|不过|然而|\bbut\b|\bhowever\b|\binstead\b)",
    re.IGNORECASE,
)
_NEGATION_PREFIX_RE = re.compile(
    r"(?:未执行|未进行|未运行|未触发|未做|并未|没有执行|没有运行|没有|不执行|不要|严禁|禁止|切勿|勿执行|无需|无须|跳过|避免|已阻止|已拦截"
    r"|\bdid\s+not\b|\bdidn't\b|\bnot\s+(?:run|execute|perform|use)\b|\bnever\b"
    r"|\bdo\s+not\b|\bdon't\b|\bwithout\b|\bavoid\b|\bforbid(?:den)?\b"
    r"|\bprohibit(?:ed)?\b|\bskip(?:ped)?\b|\brefused\b|\bno\s+)",
    re.IGNORECASE,
)
_VERDICT_LINE_RE = re.compile(r"VERDICT\s*:\s*(APPROVE|REVISE|NEED_HUMAN)\b", re.IGNORECASE)
_VERDICT_ANCHORED_RE = re.compile(
    r"^\s*(?:[-*•>#]+\s*)?(?:\*\*|__)?VERDICT(?:\*\*|__)?\s*[:：]\s*(?:\*\*|__)?(APPROVE|REVISE|NEED_HUMAN)(?:\*\*|__)?\b",
    re.IGNORECASE | re.MULTILINE,
)
_VERDICT_STANDALONE_RE = re.compile(r"^\s*(APPROVE|REVISE|NEED_HUMAN)\s*$", re.IGNORECASE | re.MULTILINE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)


def _is_negated_high_risk(text: str, match_start: int) -> bool:
    window = text[max(0, match_start - 48) : match_start]
    breaks = list(_CLAUSE_BREAK_RE.finditer(window))
    if breaks:
        window = window[breaks[-1].end() :]
    contrasts = list(_CONTRAST_RE.finditer(window))
    if contrasts:
        window = window[contrasts[-1].end() :]
    return bool(_NEGATION_PREFIX_RE.search(window))


def _extract_snippet(text: str, start: int, end: int, max_len: int = 80) -> str:
    raw = " ".join(text[max(0, start - 25) : min(len(text), end + 25)].split())
    if len(raw) <= max_len:
        return raw
    return raw[: max_len - 3] + "..."


def detect_high_risk_matches(text: str) -> list[tuple[str, str]]:
    """Return non-negated high-risk hits as (label, context_snippet<=80chars)."""
    if not text:
        return []
    matches: list[tuple[str, str]] = []
    for label, pat in HIGH_RISK_PATTERNS:
        for m in pat.finditer(text):
            if _is_negated_high_risk(text, m.start()):
                continue
            matches.append((label, _extract_snippet(text, m.start(), m.end())))
            break
    return matches


def detect_high_risk(text: str) -> list[str]:
    return [label for label, _ in detect_high_risk_matches(text)]


def format_high_risk_reason(source: str, matches: list[tuple[str, str]]) -> str:
    labels = ", ".join(label for label, _ in matches)
    snippet = matches[0][1] if matches else ""
    return f"High-risk keyword(s) in {source}: {labels} | snippet: {snippet}"


def parse_human_control_command(note: str, *, allow_revise: bool = False) -> tuple[str | None, str]:
    """Parse explicit approval command from the first non-empty line of a human note."""
    lines = [ln.strip() for ln in (note or "").splitlines() if ln.strip()]
    if not lines:
        return (None, "")
    pat = _BLUEPRINT_CMD_RE if allow_revise else _CONTROL_CMD_RE
    match = pat.match(lines[0])
    if not match:
        return (None, "\n".join(lines))
    cmd = match.group(1).upper()
    extra_parts = []
    if match.group(2) and match.group(2).strip():
        extra_parts.append(match.group(2).strip())
    extra_parts.extend(lines[1:])
    return (cmd, "\n".join(extra_parts).strip())


def parse_blueprint_response(text: str, max_phases: int) -> tuple[str, list[dict]]:
    """Parse blueprint planner output into (markdown, normalized_phases)."""
    raw = (text or "").strip()
    candidates: list[str] = [raw]
    for match in _FENCED_JSON_RE.finditer(raw):
        candidates.append(match.group(1))
    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(raw[first_brace : last_brace + 1])

    bp_md = ""
    phases_raw: list = []
    for candidate in candidates:
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("phases"), list):
            phases_raw = obj["phases"]
            if isinstance(obj.get("blueprint_markdown"), str):
                bp_md = obj["blueprint_markdown"].strip()
            break

    phases: list[dict] = []
    for idx, item in enumerate(phases_raw, start=1):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or f"P{idx}").strip()
        title = str(item.get("title") or pid).strip()
        scope = str(item.get("scope") or title).strip()
        interfaces = str(item.get("interfaces") or "").strip()
        verification = str(item.get("verification") or "Run relevant unit tests and verify acceptance criteria.").strip()
        tier = protocol.normalize_tier(item.get("tier"), "standard")
        phases.append(
            {
                "id": pid,
                "title": title,
                "scope": scope,
                "interfaces": interfaces,
                "verification": verification,
                "tier": tier,
                "status": "PENDING",
                "tasks": [],
                "commit": "",
            }
        )
        if len(phases) >= max_phases:
            break

    if not bp_md and phases:
        lines = ["# Project Blueprint", "", "## Phases"]
        for p in phases:
            lines.append(f"### {p['id']}: {p['title']} (`{p['tier']}`)")
            lines.append(f"- Scope: {p['scope']}")
            if p["interfaces"]:
                lines.append(f"- Interfaces: {p['interfaces']}")
            lines.append(f"- Verification: {p['verification']}")
            lines.append("")
        bp_md = "\n".join(lines).strip()

    return (bp_md, phases)


def _extract_blueprint_phase_section(bp_md: str, phase: dict) -> str:
    pid = str(phase.get("id") or "")
    lines = (bp_md or "").splitlines()
    captured: list[str] = []
    in_section = False
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("#") and pid and re.search(rf"\b{re.escape(pid)}\b", stripped):
            in_section = True
            captured.append(ln)
            continue
        if in_section:
            if stripped.startswith("## ") or (stripped.startswith("### ") and not re.search(rf"\b{re.escape(pid)}\b", stripped)):
                break
            captured.append(ln)
    if captured:
        return "\n".join(captured).strip()
    return (
        f"### {pid}: {phase.get('title', pid)}\n"
        f"- Scope: {phase.get('scope', '')}\n"
        f"- Interfaces: {phase.get('interfaces', '')}\n"
        f"- Verification: {phase.get('verification', '')}"
    )


def _add_human_directive(
    repo: Path,
    state: dict,
    text: str,
    *,
    log_board: bool = True,
) -> dict:
    cleaned = text.strip()
    directives = state.setdefault("active_human_directives", [])
    for existing in directives:
        if not existing.get("covered") and str(existing.get("text", "")).strip() == cleaned:
            return existing
    entry = {
        "id": f"H{len(directives) + 1}",
        "at": protocol.utc_now_iso(),
        "text": cleaned,
        "covered": False,
        "injected_into": [],
    }
    directives.append(entry)
    state.setdefault("human_notes", []).append({"at": entry["at"], "text": cleaned})
    state["updated_at"] = entry["at"]
    protocol.save_state(repo, state)
    if log_board:
        protocol.append_board(repo, "Human", cleaned)
    return entry


def _get_uncovered_directives(state: dict) -> list[dict]:
    directives = state.get("active_human_directives")
    if not isinstance(directives, list):
        return []
    return [d for d in directives if isinstance(d, dict) and not d.get("covered")]


def _mark_directives_covered_for_task(state: dict, task_id: str) -> None:
    for d in _get_uncovered_directives(state):
        injected = d.get("injected_into")
        if isinstance(injected, list) and task_id in injected:
            d["covered"] = True


def parse_review_verdict(text: str, *, strict: bool = False) -> tuple[str, str]:
    """Parse review verdict as (APPROVE|REVISE|NEED_HUMAN, feedback).

    In strict mode (used by FINAL_VERIFY), ignores fenced code blocks, requires
    an anchored VERDICT line or JSON object, and fails closed to NEED_HUMAN/REVISE
    on contradictory or malformed output so log noise can never falsely approve.
    """
    raw = (text or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and isinstance(obj.get("verdict"), str):
                verdict = obj["verdict"].strip().upper()
                if verdict in ("APPROVE", "REVISE", "NEED_HUMAN"):
                    feedback = str(obj.get("feedback") or obj.get("reason") or raw)
                    return (verdict, feedback)
        except json.JSONDecodeError:
            pass
    cleaned = _FENCED_BLOCK_RE.sub("", raw)
    anchored = [m.group(1).upper() for m in _VERDICT_ANCHORED_RE.finditer(cleaned)]
    if anchored:
        if strict and len(set(anchored)) > 1:
            if "NEED_HUMAN" in anchored:
                return ("NEED_HUMAN", raw)
            if "REVISE" in anchored:
                return ("REVISE", raw)
        return (anchored[-1], raw)
    if strict:
        return ("REVISE", raw)
    standalone = [m.group(1).upper() for m in _VERDICT_STANDALONE_RE.finditer(cleaned)]
    if standalone:
        return (standalone[-1], raw)
    upper = cleaned.upper()
    for token in ("NEED_HUMAN", "REVISE"):
        if re.search(rf"\b{token}\b", upper):
            return (token, raw)
    return ("REVISE", raw)


_FENCED_BLOCK_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*\n?([\s\S]*?)```")
_TASK_WRAPPER_HINT_RE = re.compile(r'\{\s*"(?:tasks|plan|items|data)"')


def _normalize_tasks(items: list, max_tasks: int) -> list[dict]:
    normalized: list[dict] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        has_core = any(
            isinstance(item.get(k), str) and item[k].strip()
            for k in ("title", "instructions", "description")
        )
        if not has_core:
            continue
        tid = str(item.get("id") or f"T{idx}").strip()
        title = str(item.get("title") or item.get("description") or tid).strip()
        instructions = str(item.get("instructions") or item.get("description") or title).strip()
        acceptance = str(item.get("acceptance") or "Changes satisfy task instructions and pass review.").strip()
        tier = protocol.normalize_tier(item.get("tier"), "standard")
        tier_reason = str(item.get("tier_reason") or "").strip()
        raw_targets = item.get("target_files")
        target_files = (
            [str(p).strip() for p in raw_targets if isinstance(p, str) and p.strip()]
            if isinstance(raw_targets, list)
            else []
        )
        raw_verify = item.get("verify_cmds")
        verify_cmds = (
            [str(c).strip() for c in raw_verify if isinstance(c, str) and c.strip()]
            if isinstance(raw_verify, list)
            else []
        )
        task_text = "\n".join((title, instructions, acceptance, tier_reason))
        lane_hint = suggest_execution_lane(
            task_text,
            _is_security_or_high_risk_task(
                {"title": title, "instructions": instructions, "acceptance": acceptance}
            ),
        )
        normalized.append(
            {
                "id": tid,
                "title": title,
                "instructions": instructions,
                "acceptance": acceptance,
                "tier": tier,
                "tier_reason": tier_reason,
                "target_files": target_files,
                "verify_cmds": verify_cmds,
                "lane_hint": lane_hint,
                "status": "PENDING",
                "rounds_used": 0,
            }
        )
        if len(normalized) >= max_tasks:
            break
    return normalized


def _extract_tasks_from_obj(obj: object, max_tasks: int) -> list[dict]:
    if isinstance(obj, list):
        return _normalize_tasks(obj, max_tasks)
    if not isinstance(obj, dict):
        return []
    for key in ("tasks", "plan", "items"):
        val = obj.get(key)
        if isinstance(val, list):
            res = _normalize_tasks(val, max_tasks)
            if res:
                return res
        elif isinstance(val, dict):
            for sub_key in ("tasks", "items"):
                sub_val = val.get(sub_key)
                if isinstance(sub_val, list):
                    res = _normalize_tasks(sub_val, max_tasks)
                    if res:
                        return res
    data = obj.get("data")
    if isinstance(data, dict):
        for sub_key in ("tasks", "items"):
            sub_val = data.get(sub_key)
            if isinstance(sub_val, list):
                res = _normalize_tasks(sub_val, max_tasks)
                if res:
                    return res
    return []


def _scan_json_tail_to_head(text: str, max_tasks: int) -> list[dict]:
    if not text:
        return []
    decoder = json.JSONDecoder()
    try:
        direct_obj = json.loads(text)
    except json.JSONDecodeError:
        direct_obj = None
    if direct_obj is not None:
        res = _extract_tasks_from_obj(direct_obj, max_tasks)
        if res:
            return res

    # Scan all fenced code blocks from tail to head.
    blocks = list(_FENCED_BLOCK_RE.finditer(text))
    for match in reversed(blocks):
        body = match.group(1).strip()
        if not body:
            continue
        try:
            block_obj = json.loads(body)
        except json.JSONDecodeError:
            block_obj = None
        if block_obj is not None:
            res = _extract_tasks_from_obj(block_obj, max_tasks)
            if res:
                return res
        inner_positions = [i for i, ch in enumerate(body) if ch in "{["]
        for pos in reversed(inner_positions[-500:]):
            try:
                inner_obj, _ = decoder.raw_decode(body, pos)
            except json.JSONDecodeError:
                continue
            res = _extract_tasks_from_obj(inner_obj, max_tasks)
            if res:
                return res

    # Scan raw JSON object/array starts from tail to head (O(N)-bounded).
    candidate_positions: set[int] = set(m.start() for m in _TASK_WRAPPER_HINT_RE.finditer(text))
    all_positions = [i for i, ch in enumerate(text) if ch in "{["]
    candidate_positions.update(all_positions[-1000:])
    for pos in sorted(candidate_positions, reverse=True):
        try:
            obj, _ = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            continue
        res = _extract_tasks_from_obj(obj, max_tasks)
        if res:
            return res
    return []


def parse_plan_tasks(text: str, max_tasks: int) -> list[dict]:
    """Parse planner output into a bounded list of normalized tasks."""
    raw = (text or "").strip()
    if not raw:
        return []
    return _scan_json_tail_to_head(raw, max_tasks)


def _save_last_plan_raw(
    repo: Path,
    label: str,
    attempt1_text: str,
    attempt1_err: str,
    attempt2_text: str = "",
    attempt2_err: str = "",
) -> Path:
    target = protocol.runtime_dir(repo) / "last_plan_raw.txt"
    sections = [
        f"# Plan Raw Output Dump ({label})",
        f"saved_at: {protocol.utc_now_iso()}",
        "",
        "## Attempt 1",
        f"raw_error: {attempt1_err or '(none)'}",
        "---",
        attempt1_text if attempt1_text else "(empty)",
    ]
    if attempt2_text or attempt2_err:
        sections.extend(
            [
                "",
                "## Attempt 2 (format repair)",
                f"raw_error: {attempt2_err or '(none)'}",
                "---",
                attempt2_text if attempt2_text else "(empty)",
            ]
        )
    protocol.atomic_write_text(target, "\n".join(sections) + "\n", encoding="utf-8")
    return target


def _parse_iso_utc(ts: object) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _update_conv_meta(state: dict, conv_id: str | None, usage: dict | None) -> None:
    if not conv_id:
        return
    u = usage if isinstance(usage, dict) else {}
    ctx = int(u.get("fresh_in") or 0) + int(u.get("cache_read") or 0)
    meta_map = state.setdefault("conv_meta", {})
    prev = meta_map.get(conv_id) if isinstance(meta_map.get(conv_id), dict) else {}
    last_ctx = ctx if ctx > 0 else int(prev.get("last_ctx_tokens") or 0)
    meta_map[conv_id] = {
        "last_active_ts": protocol.utc_now_iso(),
        "last_ctx_tokens": last_ctx,
    }


def _should_rebuild_stale_context(
    cfg: dict,
    state: dict,
    conv_id: str | None,
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, int, int]:
    """Return (should_rebuild, idle_sec, last_ctx_tokens) for long-pause stale cache guard."""
    stale_sec = protocol._parse_nonneg_int(cfg.get("cache_stale_rebuild_sec"), 900)
    min_ctx = protocol._parse_nonneg_int(cfg.get("cache_stale_min_ctx"), 30000)
    if stale_sec <= 0 or min_ctx <= 0 or not conv_id:
        return (False, 0, 0)
    meta_map = state.get("conv_meta") if isinstance(state.get("conv_meta"), dict) else {}
    meta = meta_map.get(conv_id) if isinstance(meta_map.get(conv_id), dict) else {}
    if not meta:
        return (False, 0, 0)
    last_dt = _parse_iso_utc(meta.get("last_active_ts"))
    if last_dt is None:
        return (False, 0, 0)
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    idle_sec = max(0, int((now - last_dt).total_seconds()))
    last_ctx = int(meta.get("last_ctx_tokens") or 0)
    return (idle_sec >= stale_sec and last_ctx >= min_ctx, idle_sec, last_ctx)


def _format_verify_result_block(verify_result: dict | None, *, include_header: bool = True) -> str:
    if not isinstance(verify_result, dict):
        return ""
    cmds = verify_result.get("commands") if isinstance(verify_result.get("commands"), list) else []
    if not cmds:
        return ""
    lines: list[str] = []
    if include_header:
        lines.append("TRUSTED PYTHON VERIFY RECEIPT (executed by worker.py after code edits):")
    for entry in cmds:
        if not isinstance(entry, dict):
            continue
        cmd = str(entry.get("cmd") or "")
        st = str(entry.get("status") or "unknown")
        ec = entry.get("exit_code")
        dur = entry.get("duration_sec", 0.0)
        reason = str(entry.get("reason") or "").strip()
        extra = f" | reason={reason}" if reason else ""
        lines.append(f"- [{st}] exit={ec} ({dur}s) `{cmd}`{extra}")
        excerpt = str(entry.get("error_excerpt") or "").strip()
        if excerpt:
            lines.append("```text\n" + excerpt + "\n```")
    return "\n".join(lines)


def _format_hygiene_result_block(hygiene_result: dict | None, *, include_header: bool = True) -> str:
    if not isinstance(hygiene_result, dict) or not hygiene_result.get("ran"):
        return ""
    checks = hygiene_result.get("checks") if isinstance(hygiene_result.get("checks"), list) else []
    files = hygiene_result.get("files") if isinstance(hygiene_result.get("files"), list) else []
    lines: list[str] = []
    if include_header:
        file_list = ", ".join(str(f) for f in files) if files else "(none)"
        lines.append(f"TRUSTED PYTHON HYGIENE RECEIPT (changed files only: {file_list}):")
    for entry in checks:
        if not isinstance(entry, dict):
            continue
        st = str(entry.get("status") or "unknown")
        if st == "skipped_missing":
            continue
        tool = str(entry.get("tool") or "")
        res_mode = str(entry.get("resolution") or "")
        ec = entry.get("exit_code")
        lines.append(f"- [{st}] {tool} ({res_mode}) exit={ec}")
        excerpt = str(entry.get("error_excerpt") or "").strip()
        if excerpt:
            lines.append("```text\n" + excerpt + "\n```")
    return "\n".join(lines)


def build_stale_rebuild_code_prompt_parts(
    repo: Path | str | None,
    task: dict,
    round_num: int,
    review_feedback: str,
    human_notes: list[str],
    diff_4kb: str,
    *,
    run_id: str | None = None,
    timestamp: str | None = None,
    aoci_usable: bool = False,
    has_aoci: bool = False,
) -> dict[str, str]:
    static_prefix = _build_static_prefix(repo, "code")
    aoci_note = "Do NOT call aoci tools (index is empty)." if (has_aoci and not aoci_usable) else ""
    targets = task.get("target_files") if isinstance(task.get("target_files"), list) else []
    parts = [
        f"Run ID: {run_id or ''}",
        f"Timestamp: {timestamp or protocol.utc_now_iso()}",
        f"Task ID: {task['id']} (round {round_num})",
        f"Title: {task['title']}",
        "CONTEXT REBUILD NOTE: Previous session cache expired after a long pause; continue from this compact state packet without re-reading the whole repository.",
        f"Acceptance criteria:\n{task['acceptance']}",
    ]
    if targets:
        parts.append("Target files:\n" + "\n".join(f"- {p}" for p in targets))
    if diff_4kb:
        parts.append(f"Current scoped diff (<=4KB):\n```diff\n{diff_4kb}\n```")
    if review_feedback:
        parts.append(f"Feedback / error to address:\n{review_feedback}")
    if human_notes:
        parts.append("Human directives (HIGH PRIORITY):\n" + "\n".join(f"- {n}" for n in human_notes))
    if aoci_note:
        parts.append(aoci_note)
    parts.append("Apply the minimal fix cleanly, stay within task scope, and summarize changes and test results.")
    return _compose_prompt_parts(static_prefix, parts)


def _build_stale_rebuild_code_prompt(
    task: dict,
    round_num: int,
    review_feedback: str,
    human_notes: list[str],
    diff_4kb: str,
    *,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    repo: Path | str | None = None,
    run_id: str | None = None,
    timestamp: str | None = None,
) -> str:
    return build_stale_rebuild_code_prompt_parts(
        repo,
        task,
        round_num,
        review_feedback,
        human_notes,
        diff_4kb,
        run_id=run_id,
        timestamp=timestamp,
        aoci_usable=aoci_usable,
        has_aoci=has_aoci,
    )["prompt"]


def _record_usage(
    repo: Path,
    *,
    phase: str,
    task_id: str,
    run_id: str,
    role: str,
    round_num: int,
    profile: dict | None,
    status: str,
    usage: dict | None,
    is_retry: bool = False,
    retry_reason: str = "",
    conversation_id: str | None = None,
    warn_calls_threshold: int = 0,
) -> None:
    """Safely append one token-usage record to .agent_team/usage.jsonl and emit soft warnings."""
    try:
        prof = profile if isinstance(profile, dict) else {}
        u = usage if isinstance(usage, dict) else {}
        fresh_in = int(u.get("fresh_in") or 0)
        cache_read = int(u.get("cache_read") or 0)
        output_tokens = int(u.get("output_tokens") or 0)
        calls = int(u.get("calls") or 0)
        ratio = u.get("cache_hit_ratio")
        if ratio is None and (fresh_in + cache_read) > 0:
            ratio = round(cache_read / (fresh_in + cache_read), 4)
        protocol.append_usage_record(
            repo,
            {
                "ts": protocol.utc_now_iso(),
                "phase": str(phase or ""),
                "task_id": str(task_id or ""),
                "run_id": str(run_id or ""),
                "role": str(role or ""),
                "round": int(round_num or 1),
                "model": str(prof.get("model") or ""),
                "effort": str(prof.get("effort") or ""),
                "tier": str(prof.get("tier") or ""),
                "status": str(status or "UNKNOWN"),
                "is_retry": bool(is_retry),
                "retry_reason": str(retry_reason or ""),
                "calls": calls,
                "fresh_in": fresh_in,
                "cache_read": cache_read,
                "output_tokens": output_tokens,
                "cache_hit_ratio": ratio,
                "source": str(u.get("source") or "none"),
                "session_mode": str(prof.get("session_mode") or u.get("session_mode") or "legacy"),
                "state_source": str(u.get("state_source") or ""),
                "fallback_reason": str(u.get("fallback_reason") or ""),
                "elapsed_sec": u.get("elapsed_sec"),
                "conversation_id": str(conversation_id or ""),
            },
        )
        if warn_calls_threshold > 0 and calls > warn_calls_threshold:
            protocol.append_board(
                repo,
                "commander",
                f"[WARN:high_calls] {run_id} role={role} calls={calls} > {warn_calls_threshold}",
            )
    except Exception:
        pass


def _phase_progress_text(state: dict) -> str:
    phase_id = str(state.get("current_phase_id") or "")
    phases = state.get("phases") if isinstance(state.get("phases"), list) else []
    for phase in phases:
        if isinstance(phase, dict) and str(phase.get("id") or "") == phase_id:
            tasks = [t for t in (phase.get("tasks") or []) if isinstance(t, dict)]
            done = sum(1 for t in tasks if t.get("status") in ("DONE", "SKIPPED"))
            return f"{done}/{len(tasks)}" if tasks else ""
    return ""


def _live_status_update(repo: Path, state: dict, **fields) -> None:
    try:
        payload = {
            "phase": str(state.get("current_phase_id") or ""),
            "phase_progress": _phase_progress_text(state),
        }
        payload.update(fields)
        protocol.update_live_status(repo, **payload)
    except Exception:
        pass


def _make_activity_callback(
    repo: Path,
    state: dict,
    *,
    task_id: str,
    role: str,
    model: str,
):
    def _callback(activity: str, detail_target: str = "") -> None:
        human_action = protocol.describe_activity(activity, detail_target)
        _live_status_update(
            repo,
            state,
            task_id=task_id,
            role=role,
            model=model,
            state_source="cli_event",
            human_action=human_action,
            detail_target=detail_target,
            event=f"{activity} {detail_target}".strip(),
        )
        protocol.maybe_set_terminal_title(f"{task_id} {human_action}")

    return _callback


def _check_budget_guard(
    repo: Path,
    cfg: dict,
    state: dict,
    args: argparse.Namespace,
) -> tuple[bool, str]:
    """Enforce optional recorded-estimate budget guard via usage_report single source."""
    guards = cfg.get("budget_guards") if isinstance(cfg.get("budget_guards"), dict) else {}

    def _nonneg_float(value: object) -> float:
        if isinstance(value, bool):
            return 0.0
        try:
            num = float(value)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, num) if math.isfinite(num) else 0.0

    max5 = _nonneg_float(guards.get("max_recorded_est_5h_usd"))
    max7 = _nonneg_float(guards.get("max_recorded_est_7d_usd"))
    if max5 <= 0 and max7 <= 0:
        return (False, "")
    on_exceed = str(guards.get("on_exceed") or "need_human").strip().lower()
    if on_exceed not in ("need_human", "downgrade_eco", "downgrade_economy"):
        on_exceed = "need_human"
    downgrade_target = str(guards.get("downgrade_preset") or "eco").strip().lower()
    hard_mult = _nonneg_float(guards.get("hard_stop_multiplier"))
    if hard_mult <= 0:
        hard_mult = 1.5
    try:
        summary = usage_report.summarize_recorded_windows(
            protocol.read_usage_records(repo),
            exclude_run_ids=guards.get("exclude_run_ids"),
            pricing_reference=usage_report.load_pricing_reference(repo, cfg),
        )
        windows = summary.get("windows") or {}
        est5 = float(((windows.get("5h") or {}).get("totals") or {}).get("estimated_usd") or 0.0)
        est7 = float(((windows.get("7d") or {}).get("totals") or {}).get("estimated_usd") or 0.0)
    except Exception:
        return (False, "")
    exceeded: list[str] = []
    if max5 > 0 and est5 > max5:
        exceeded.append(f"5h est=${est5:.4f} > ${max5:.4f}")
    if max7 > 0 and est7 > max7:
        exceeded.append(f"7d est=${est7:.4f} > ${max7:.4f}")
    if not exceeded:
        return (False, "")

    bg_state = state.get("budget_guard_state") if isinstance(state.get("budget_guard_state"), dict) else {}
    if bg_state.get("approved_override"):
        approved_at = bg_state.get("approved_at_usd") if isinstance(bg_state.get("approved_at_usd"), dict) else {}
        prev5 = float(approved_at.get("5h") or 0.0)
        prev7 = float(approved_at.get("7d") or 0.0)
        if est5 <= prev5 + 1e-6 and est7 <= prev7 + 1e-6:
            return (False, "")

    reason = (
        "BUDGET_GUARD exceeded local recorded reference estimate: "
        + "; ".join(exceeded)
        + " (local usage.jsonl estimate only, not account balance or final bill)"
    )
    guard_record: dict[str, Any] = {
        "triggered": True,
        "reason": reason,
        "est_5h_usd": round(est5, 6),
        "est_7d_usd": round(est7, 6),
        "limit_5h_usd": max5,
        "limit_7d_usd": max7,
        "on_exceed": on_exceed,
        "timestamp": protocol.utc_now_iso(),
    }

    if on_exceed in ("downgrade_eco", "downgrade_economy"):
        target = "economy" if on_exceed == "downgrade_economy" else downgrade_target
        hard_breach = hard_mult > 1.0 and (
            (max5 > 0 and est5 > max5 * hard_mult) or (max7 > 0 and est7 > max7 * hard_mult)
        )
        if not hard_breach:
            changed, prev_preset, new_preset = protocol.downgrade_preset_for_quota(cfg, target)
            if changed:
                state["preset"] = new_preset
                guard_record["action"] = f"downgraded:{prev_preset}->{new_preset}"
                state["budget_guard_state"] = guard_record
                protocol.save_state(repo, state)
                protocol.append_board(
                    repo,
                    "commander",
                    f"[BUDGET_GUARD:DOWNGRADE] {prev_preset}->{new_preset}; {reason}",
                )
                return (False, "")
        guard_record["action"] = "need_human_circuit_breaker"
        protocol.append_board(
            repo,
            "commander",
            f"[BUDGET_GUARD:CIRCUIT_BREAKER] {reason}",
        )
    else:
        guard_record["action"] = "need_human"
        protocol.append_board(
            repo,
            "commander",
            f"[BUDGET_GUARD:NEED_HUMAN] {reason}",
        )

    state["budget_guard_state"] = guard_record
    protocol.save_state(repo, state)
    _live_status_update(
        repo,
        state,
        state_source="orchestrator_inferred",
        human_action="等待人工确认",
        detail_target="",
        event="budget guard triggered",
    )
    decision = trigger_need_human(
        repo,
        state,
        reason,
        gate="BUDGET_GUARD",
        non_interactive=getattr(args, "non_interactive", False),
        poll=float(getattr(args, "poll", 1.0) or 1.0),
    )
    if decision in ("APPROVE", "RESUME"):
        state["budget_guard_state"]["approved_override"] = True
        state["budget_guard_state"]["approved_at_usd"] = {"5h": round(est5, 6), "7d": round(est7, 6)}
        protocol.save_state(repo, state)
        return (False, "")
    if decision in ("HALT", "ABORT", "SKIP"):
        return (True, reason)
    return (False, "")


_COMMANDER_WARM_SESSIONS: dict[tuple[str, str], WarmStreamSession] = {}


def _run_commander_agent(
    repo: Path,
    prompt: str,
    *,
    role_key: str,
    mode: str,
    model: str | None,
    effort: str | None,
    resume: str | None = None,
    json_schema: dict | str | None = None,
    timeout: int | float | str = 0,
    idle_timeout: int | float = 300,
    stream: bool = True,
    on_activity=None,
    print_progress: bool = True,
    heartbeat_sec: float = 20.0,
    force_new: bool = False,
):
    cfg = protocol.load_team_config(repo)
    sess_cfg = protocol.session_settings(cfg)
    if sess_cfg["session_mode"] != "stream_json":
        return run_agy(
            prompt,
            cwd=repo,
            mode=mode,
            model=model,
            effort=effort,
            resume=resume,
            json_schema=json_schema,
            timeout=timeout,
            idle_timeout=idle_timeout,
            stream=stream,
            on_activity=on_activity,
            print_progress=print_progress,
            heartbeat_sec=heartbeat_sec,
        )
    key = (str(repo), role_key)
    sess = _COMMANDER_WARM_SESSIONS.get(key)
    if resume and (sess is None or sess.conversation_id != resume):
        return run_agy(
            prompt,
            cwd=repo,
            mode=mode,
            model=model,
            effort=effort,
            resume=resume,
            json_schema=json_schema,
            timeout=timeout,
            idle_timeout=idle_timeout,
            stream=stream,
            on_activity=on_activity,
            print_progress=print_progress,
            heartbeat_sec=heartbeat_sec,
        )
    if sess is None:
        sess = WarmStreamSession(
            repo,
            role=role_key,
            mode=mode,
            model=model,
            effort=effort,
            agy_bin=os.environ.get("AGY_BIN"),
            json_schema=json_schema,
            timeout=timeout,
            idle_timeout=idle_timeout,
            on_activity=on_activity,
            print_progress=print_progress,
            heartbeat_sec=heartbeat_sec,
            warm_ttl_sec=float(sess_cfg["warm_ttl_sec"]),
            max_context_tokens=int(sess_cfg["max_context_tokens"]),
            max_turns=int(sess_cfg["max_turns"]),
            connect_retries=int(sess_cfg["connect_retries"]),
            connect_backoff_sec=float(sess_cfg["connect_backoff_sec"]),
        )
        _COMMANDER_WARM_SESSIONS[key] = sess
    else:
        sess.warm_ttl_sec = float(sess_cfg["warm_ttl_sec"])
        sess.max_context_tokens = int(sess_cfg["max_context_tokens"])
        sess.max_turns = int(sess_cfg["max_turns"])
        sess.connect_retries = int(sess_cfg["connect_retries"])
        sess.connect_backoff_sec = float(sess_cfg["connect_backoff_sec"])
    if force_new:
        sess.close("forced_cold_session")
    return sess.run_turn(
        prompt,
        role=role_key,
        model=model,
        effort=effort,
        mode=mode,
        json_schema=json_schema,
        timeout=timeout,
        idle_timeout=idle_timeout,
        on_activity=on_activity,
        print_progress=print_progress,
        heartbeat_sec=heartbeat_sec,
    )


def _cap_report_text(text: str, max_chars: int = 4000) -> str:
    raw = str(text or "")
    if len(raw) <= max_chars:
        return raw
    head = max_chars * 2 // 3
    tail = max_chars - head
    omitted = len(raw) - head - tail
    return f"{raw[:head].rstrip()}\n... ({omitted} chars omitted) ...\n{raw[-tail:].lstrip()}"


def _plan_tasks_with_repair(
    repo: Path,
    label: str,
    prompt: str,
    max_tasks: int,
    commander_profile: dict,
    *,
    phase: str = "",
    task_id: str = "PLANNER",
) -> tuple[int, list[dict], str | None, str, Path | None]:
    """Run planner and retry once via --resume format repair if output is empty/unparseable."""
    plan_state = protocol.load_state(repo)
    _live_status_update(
        repo,
        plan_state,
        phase=phase or "PLANNER",
        phase_progress="",
        task_id=task_id,
        role="commander:planner",
        model=str(commander_profile.get("model") or ""),
        state_source="orchestrator_inferred",
        human_action="等待模型响应",
        detail_target="",
        step_started_at=protocol.utc_now_iso(),
        step_elapsed_sec=0,
        event=f"planner start {task_id}",
    )
    planner_activity = _make_activity_callback(
        repo,
        plan_state,
        task_id=task_id,
        role="commander:planner",
        model=str(commander_profile.get("model") or ""),
    )
    res1 = _run_commander_agent(
        repo,
        prompt,
        role_key="commander:planner",
        mode=COMMANDER_MODE,
        model=commander_profile["model"] or None,
        effort=commander_profile["effort"] or None,
        json_schema=PLAN_JSON_SCHEMA,
        timeout=commander_profile["timeout"],
        idle_timeout=commander_profile["idle_timeout"],
        stream=True,
        on_activity=planner_activity,
    )
    rc1, text1, conv1, err1 = res1
    _record_usage(
        repo,
        phase=phase,
        task_id=task_id,
        run_id=f"{task_id}-r1-planner",
        role="commander:planner",
        round_num=1,
        profile=commander_profile,
        status="DONE" if rc1 == 0 else "ERROR",
        usage=getattr(res1, "usage", None),
        is_retry=False,
        retry_reason="" if rc1 == 0 else "planner_error",
        conversation_id=conv1,
    )
    if rc1 != 0:
        raw_path = _save_last_plan_raw(repo, label, text1, err1) if (text1 or err1) else None
        return (rc1, [], conv1, err1, raw_path)

    tasks1 = parse_plan_tasks(text1, max_tasks)
    if tasks1:
        return (0, tasks1, conv1, "", None)

    print(
        f"[commander] {label} returned unparseable task JSON; retrying once with --resume format repair...",
        flush=True,
    )
    protocol.append_board(
        repo,
        "commander",
        f"[PLAN_REPAIR] {label} unparseable; retrying once via --resume (conv={conv1 or 'none'})",
    )
    repair_prompt = (
        "FORMAT REPAIR ONLY: Your previous response could not be parsed as a valid task list. "
        "Do NOT read or inspect any files, do NOT run any tools, and do NOT write any prose or explanation. "
        f"Return ONLY raw JSON matching {{\"tasks\": [{{\"id\": \"T1\", \"title\": \"...\", "
        f"\"instructions\": \"...\", \"acceptance\": \"...\", \"tier\": \"light|standard|heavy\", "
        f"\"tier_reason\": \"...\"}}]}} with 1 to {max_tasks} executable tasks."
    )
    res2 = _run_commander_agent(
        repo,
        repair_prompt,
        role_key="commander:planner",
        mode=COMMANDER_MODE,
        model=commander_profile["model"] or None,
        effort=commander_profile["effort"] or None,
        resume=conv1,
        json_schema=PLAN_JSON_SCHEMA,
        timeout=commander_profile["timeout"],
        idle_timeout=commander_profile["idle_timeout"],
        stream=True,
        on_activity=planner_activity,
    )
    rc2, text2, conv2, err2 = res2
    final_conv = conv2 or conv1
    _record_usage(
        repo,
        phase=phase,
        task_id=task_id,
        run_id=f"{task_id}-r2-plan-repair",
        role="commander:planner",
        round_num=2,
        profile=commander_profile,
        status="DONE" if rc2 == 0 else "ERROR",
        usage=getattr(res2, "usage", None),
        is_retry=True,
        retry_reason="plan_format_repair",
        conversation_id=final_conv,
    )
    if rc2 == 0:
        tasks2 = parse_plan_tasks(text2, max_tasks)
        if tasks2:
            return (0, tasks2, final_conv, "", None)

    raw_path = _save_last_plan_raw(repo, label, text1, err1, text2, err2)
    preview = " ".join((text2 or text1 or "").split())[:160] or "(empty)"
    detail = f"raw saved to {raw_path} | preview: {preview}"
    if err2:
        detail = f"{err2[:120]} | {detail}"
    return (rc2 if rc2 != 0 else 0, [], final_conv, detail, raw_path)


def trigger_need_human(
    repo: Path,
    state: dict,
    reason: str,
    *,
    gate: str = "",
    non_interactive: bool = False,
    poll: float = 1.0,
) -> str:
    """Enter NEED_HUMAN state, ring bell, and require explicit APPROVE/RESUME/SKIP/ABORT."""
    state["status"] = "NEED_HUMAN"
    state["gate"] = gate
    state["need_human_reason"] = reason
    state["updated_at"] = protocol.utc_now_iso()
    protocol.save_state(repo, state)
    _live_status_update(
        repo,
        state,
        state_source="orchestrator_inferred",
        human_action="等待人工确认",
        detail_target="",
        event=f"NEED_HUMAN {gate or 'GATE'}",
    )
    tag = f"[NEED_HUMAN] [{gate}] " if gate else "[NEED_HUMAN] "
    protocol.append_board(repo, "commander", f"{tag}{reason}")
    print(f"\a\n[commander] {tag}{reason}", flush=True)
    if non_interactive:
        print("[commander] non-interactive mode: halting with exit code 2.", flush=True)
        return "HALT"

    print(
        f"[commander] paused. Send APPROVE / RESUME / SKIP / ABORT (first line) to {protocol.inbox_path(repo)}.",
        flush=True,
    )
    while True:
        note = protocol.consume_inbox_human(repo)
        if note:
            cmd, extra = parse_human_control_command(note)
            if cmd is None:
                _add_human_directive(repo, state, note)
                state["status"] = "NEED_HUMAN"
                state["gate"] = gate
                state["updated_at"] = protocol.utc_now_iso()
                protocol.save_state(repo, state)
                reminder = (
                    "[NEED_HUMAN] 收到非审批备注已保留待执行，当前仍处于停机态；"
                    "请发送首行 APPROVE / RESUME / SKIP / ABORT 放行。"
                )
                protocol.append_board(repo, "commander", reminder)
                print(f"[commander] {reminder}", flush=True)
                time.sleep(max(0.1, poll))
                continue

            now = protocol.utc_now_iso()
            state.setdefault("human_notes", []).append(
                {"at": now, "text": note, "control": cmd, "resumed": cmd != "ABORT"}
            )
            protocol.append_board(repo, "Human", note)

            if cmd == "ABORT":
                state["status"] = "FAILED"
                state["gate"] = ""
                state["need_human_reason"] = f"Aborted by human: {extra or reason}"
                state["updated_at"] = now
                protocol.save_state(repo, state)
                _live_status_update(
                    repo,
                    state,
                    task_id="ABORTED",
                    role="commander",
                    state_source="orchestrator_inferred",
                    human_action="已中止（ABORTED）",
                    detail_target="",
                    step_elapsed_sec=0,
                    event=f"ABORTED {state['need_human_reason'][:80]}",
                )
                protocol.append_board(repo, "commander", f"[ABORT] {state['need_human_reason']}")
                print(f"[commander] aborted by human: {extra or reason}", flush=True)
                return "ABORT"

            if extra:
                _add_human_directive(repo, state, extra, log_board=False)
            state["status"] = "RUNNING"
            state["gate"] = ""
            state["need_human_reason"] = ""
            state["updated_at"] = now
            protocol.save_state(repo, state)
            protocol.append_board(repo, "commander", f"[{cmd}] Resumed from NEED_HUMAN.")
            print(f"[commander] resumed by explicit command: {cmd}", flush=True)
            return cmd
        time.sleep(max(0.1, poll))


def trigger_blueprint_gate(
    repo: Path,
    state: dict,
    reason: str,
    *,
    non_interactive: bool = False,
    poll: float = 1.0,
) -> tuple[str, str]:
    """Single-shot BLUEPRINT_REVIEW gate accepting APPROVE / REVISE / ABORT."""
    state["status"] = "NEED_HUMAN"
    state["gate"] = "BLUEPRINT_REVIEW"
    state["need_human_reason"] = reason
    state["updated_at"] = protocol.utc_now_iso()
    protocol.save_state(repo, state)
    _live_status_update(
        repo,
        state,
        state_source="orchestrator_inferred",
        human_action="等待人工确认",
        detail_target="",
        event="NEED_HUMAN BLUEPRINT_REVIEW",
    )
    protocol.append_board(repo, "commander", f"[NEED_HUMAN] [BLUEPRINT_REVIEW] {reason}")
    print(f"\a\n[commander] [NEED_HUMAN] [BLUEPRINT_REVIEW] {reason}", flush=True)
    if non_interactive:
        print("[commander] non-interactive mode: halting at BLUEPRINT_REVIEW with exit code 2.", flush=True)
        return ("HALT", "")

    print(
        f"[commander] awaiting blueprint decision in {protocol.inbox_path(repo)} "
        "(first line: APPROVE / REVISE / ABORT).",
        flush=True,
    )
    while True:
        note = protocol.consume_inbox_human(repo)
        if note:
            cmd, extra = parse_human_control_command(note, allow_revise=True)
            if cmd is None:
                _add_human_directive(repo, state, note)
                state["status"] = "NEED_HUMAN"
                state["gate"] = "BLUEPRINT_REVIEW"
                state["updated_at"] = protocol.utc_now_iso()
                protocol.save_state(repo, state)
                reminder = (
                    "[BLUEPRINT_REVIEW] 收到非审批备注已暂存，当前仍等待蓝图把关；"
                    "请发送首行 APPROVE / REVISE / ABORT。"
                )
                protocol.append_board(repo, "commander", reminder)
                print(f"[commander] {reminder}", flush=True)
                time.sleep(max(0.1, poll))
                continue

            now = protocol.utc_now_iso()
            state.setdefault("human_notes", []).append(
                {"at": now, "text": note, "control": cmd, "gate": "BLUEPRINT_REVIEW"}
            )
            protocol.append_board(repo, "Human", note)

            if cmd == "ABORT":
                state["status"] = "FAILED"
                state["gate"] = ""
                state["need_human_reason"] = f"Blueprint aborted by human: {extra or reason}"
                state["updated_at"] = now
                protocol.save_state(repo, state)
                _live_status_update(
                    repo,
                    state,
                    task_id="ABORTED",
                    role="commander",
                    state_source="orchestrator_inferred",
                    human_action="已中止（ABORTED）",
                    detail_target="",
                    step_elapsed_sec=0,
                    event=f"ABORTED {state['need_human_reason'][:80]}",
                )
                protocol.append_board(repo, "commander", f"[ABORT] {state['need_human_reason']}")
                return ("ABORT", extra)

            if cmd == "REVISE":
                state["status"] = "PLANNING"
                state["gate"] = ""
                state["need_human_reason"] = ""
                state["updated_at"] = now
                protocol.save_state(repo, state)
                protocol.append_board(repo, "commander", "[BLUEPRINT_REVIEW:REVISE] Revising blueprint.")
                return ("REVISE", extra)

            state["status"] = "RUNNING"
            state["gate"] = ""
            state["need_human_reason"] = ""
            state["updated_at"] = now
            protocol.save_state(repo, state)
            protocol.append_board(repo, "commander", "[BLUEPRINT_REVIEW:APPROVE] Starting autonomous phases.")
            return ("APPROVE", extra)
        time.sleep(max(0.1, poll))


def poll_inbox_human(
    repo: Path,
    state: dict,
    *,
    non_interactive: bool = False,
    poll: float = 1.0,
) -> str:
    """Consume inbox_human.md, persist incremental directives, and handle pause/control."""
    note = protocol.consume_inbox_human(repo)
    if not note:
        return "OK"
    cmd, extra = parse_human_control_command(note)
    if cmd == "ABORT":
        now = protocol.utc_now_iso()
        state.setdefault("human_notes", []).append({"at": now, "text": note, "control": cmd})
        state["status"] = "FAILED"
        state["need_human_reason"] = f"Aborted via inbox_human.md: {extra or note[:120]}"
        state["updated_at"] = now
        protocol.save_state(repo, state)
        _live_status_update(
            repo,
            state,
            task_id="ABORTED",
            role="commander",
            state_source="orchestrator_inferred",
            human_action="已中止（ABORTED）",
            detail_target="",
            step_elapsed_sec=0,
            event=f"ABORTED {state['need_human_reason'][:80]}",
        )
        protocol.append_board(repo, "Human", note)
        protocol.append_board(repo, "commander", f"[ABORT] {state['need_human_reason']}")
        print(f"[commander] aborted via inbox_human.md: {note}", flush=True)
        return "ABORT"

    if _PAUSE_PREFIX_RE.search(note.strip()):
        now = protocol.utc_now_iso()
        state.setdefault("human_notes", []).append({"at": now, "text": note})
        state["updated_at"] = now
        protocol.save_state(repo, state)
        protocol.append_board(repo, "Human", note)
        print(f"[commander] received pause directive: {note}", flush=True)
        return trigger_need_human(
            repo,
            state,
            f"Pause requested via inbox_human.md: {note[:120]}",
            non_interactive=non_interactive,
            poll=poll,
        )

    if cmd in ("APPROVE", "RESUME", "SKIP"):
        if extra:
            _add_human_directive(repo, state, extra)
        else:
            now = protocol.utc_now_iso()
            state.setdefault("human_notes", []).append({"at": now, "text": note, "control": cmd})
            state["updated_at"] = now
            protocol.save_state(repo, state)
            protocol.append_board(repo, "Human", note)
        print(f"[commander] received control note outside pause: {cmd}", flush=True)
        return "OK"

    _add_human_directive(repo, state, note)
    print(f"[commander] received human directive: {note}", flush=True)

    hits = detect_high_risk_matches(note)
    if hits:
        return trigger_need_human(
            repo,
            state,
            format_high_risk_reason("human inbox", hits),
            non_interactive=non_interactive,
            poll=poll,
        )
    return "OK"


def _resolve_check_interval(team_cfg: dict, args: argparse.Namespace) -> float:
    cli_val = getattr(args, "check_interval", None)
    if cli_val is not None:
        return max(0.0, float(cli_val))
    cfg_val = team_cfg.get("check_interval_sec")
    if isinstance(cfg_val, (int, float)) and not isinstance(cfg_val, bool):
        return max(0.0, float(cfg_val))
    return 120.0


def _wait_for_report(
    repo: Path,
    role: str,
    run_id: str,
    poll: float,
    timeout: float = 0.0,
    *,
    task_id: str = "",
    check_interval_sec: float = 120.0,
) -> tuple[dict | None, str]:
    start_ts = time.monotonic()
    hard_deadline = (start_ts + timeout) if timeout > 0 else None
    next_check_ts = (start_ts + check_interval_sec) if check_interval_sec > 0 else float("inf")
    grace_sec = min(check_interval_sec if check_interval_sec > 0 else 5.0, 5.0)
    saw_worker_alive = False
    label = task_id or run_id

    while True:
        report = protocol.read_report(repo, role)
        if report and report.get("run_id") == run_id:
            return (report, "")

        hb = protocol.read_worker_heartbeat(repo, role)
        pid = hb.get("pid") if isinstance(hb, dict) else None
        worker_alive = protocol.is_pid_alive(pid) if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else False
        hb_state = str((hb or {}).get("last_activity") or (hb or {}).get("state") or "unknown") if isinstance(hb, dict) else "unknown"
        if worker_alive:
            saw_worker_alive = True

        now = time.monotonic()
        elapsed = int(now - start_ts)

        if (
            isinstance(hb, dict)
            and isinstance(pid, int)
            and not isinstance(pid, bool)
            and pid > 0
            and not worker_alive
            and (saw_worker_alive or hb.get("task_id") == label or (now - start_ts) >= grace_sec)
        ):
            # Race-safe re-check in case worker exited right after writing the report.
            report = protocol.read_report(repo, role)
            if report and report.get("run_id") == run_id:
                return (report, "")
            print(
                f"[commander:check] task={label} role={role} elapsed={elapsed}s "
                f"state={hb_state} worker_alive=False",
                flush=True,
            )
            return (None, f"Worker {role} (pid={pid}) exited unexpectedly without writing report for {run_id}")

        if now >= next_check_ts:
            print(
                f"[commander:check] task={label} role={role} elapsed={elapsed}s "
                f"state={hb_state} worker_alive={worker_alive}",
                flush=True,
            )
            next_check_ts = now + check_interval_sec

        if hard_deadline is not None and now >= hard_deadline:
            return (None, f"Timeout waiting for {role} report {run_id}")

        time.sleep(max(0.05, poll))


def _detect_aoci_usable(repo: Path) -> bool:
    """Return True only when .aoci exists and its code index contains non-empty entries."""
    aoci_dir = repo / ".aoci"
    if not aoci_dir.is_dir():
        return False
    try:
        if not any(aoci_dir.iterdir()):
            return False
    except OSError:
        return False

    index_json = aoci_dir / "index.json"
    if index_json.is_file():
        try:
            data = json.loads(index_json.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return False
        if isinstance(data, dict):
            if "entry_count" in data and int(data.get("entry_count") or 0) == 0:
                return False
            entries = data.get("entries")
            if isinstance(entries, list) and len(entries) == 0:
                return False

    index_rel = "aoci.txt"
    cfg_path = aoci_dir / "config.json"
    if cfg_path.is_file():
        try:
            cfg_data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cfg_data, dict) and isinstance(cfg_data.get("index_path"), str) and cfg_data["index_path"].strip():
                index_rel = cfg_data["index_path"].strip()
        except (OSError, json.JSONDecodeError):
            pass

    index_file = repo / index_rel
    if not index_file.is_file():
        return False
    try:
        raw = index_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not raw.strip():
        return False

    if "#AOCI-ROOT-MANIFEST" in raw:
        code_vol_rel = ""
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("#Volume:") and "kind=code" in s:
                m = re.search(r"\bpath=([^\s]+)", s)
                if m:
                    code_vol_rel = m.group(1).strip()
                    break
        if not code_vol_rel:
            return False
        vol_file = repo / code_vol_rel
        if not vol_file.is_file():
            return False
        try:
            vol_lines = vol_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return False
        content_lines = [ln for ln in vol_lines if ln.strip() and not ln.strip().startswith("#")]
        return len(content_lines) > 0

    content_lines = [ln for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    return len(content_lines) > 0


def collect_repo_recon(repo: Path, max_entries: int = 40, agents_max_lines: int = 40) -> dict:
    """Perform lightweight read-only repository reconnaissance (Phase 0)."""
    entries: list[str] = []
    truncated = False
    try:
        top_items = sorted(repo.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        top_items = []
    for item in top_items:
        if item.name in RECON_EXCLUDE_DIRS:
            continue
        if len(entries) >= max_entries:
            truncated = True
            break
        if item.is_dir():
            entries.append(f"{item.name}/")
            try:
                children = sorted(item.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                children = []
            for child in children:
                if child.name in RECON_EXCLUDE_DIRS:
                    continue
                if len(entries) >= max_entries:
                    truncated = True
                    break
                suffix = "/" if child.is_dir() else ""
                entries.append(f"  {child.name}{suffix}")
        else:
            entries.append(item.name)

    git_status_lines: list[str] = []
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "status", "-s", "-uno"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw_status = proc.stdout.strip().splitlines()
            filtered = []
            for ln in raw_status:
                path_part = ln[3:].strip().strip('"').replace("\\", "/")
                top_seg = path_part.split("/", 1)[0]
                if top_seg in RECON_EXCLUDE_DIRS:
                    continue
                filtered.append(ln)
            git_status_lines = filtered[:25]
    except (OSError, subprocess.SubprocessError):
        git_status_lines = []

    config_files = [name for name in RECON_CONFIG_FILES if (repo / name).is_file()]
    agents_md_head = ""
    agents_path = repo / "AGENTS.md"
    if agents_path.is_file():
        try:
            lines = agents_path.read_text(encoding="utf-8", errors="replace").splitlines()
            agents_md_head = "\n".join(lines[:agents_max_lines])
        except OSError:
            agents_md_head = ""

    has_aoci = (repo / ".aoci").exists()
    aoci_usable = _detect_aoci_usable(repo) if has_aoci else False
    return {
        "entries": entries,
        "truncated": truncated,
        "git_status": "\n".join(git_status_lines),
        "git_dirty_lines": len(git_status_lines),
        "config_files": config_files,
        "has_agents_md": agents_path.is_file(),
        "agents_md_head": agents_md_head,
        "has_aoci": has_aoci,
        "aoci_usable": aoci_usable,
    }


def format_repo_recon(recon: dict) -> str:
    """Render compact recon summary block for injection into the planner prompt."""
    parts = ["REPOSITORY RECON (read-only Phase 0):"]
    entries = recon.get("entries") or []
    if entries:
        listing = "\n".join(entries)
        if recon.get("truncated"):
            listing += "\n... (truncated)"
        parts.append(f"Layout (depth<=2):\n{listing}")
    else:
        parts.append("Layout (depth<=2): (empty)")

    configs = recon.get("config_files") or []
    parts.append(f"Config files: {', '.join(configs) if configs else '(none)'}")
    if recon.get("aoci_usable"):
        parts.append(".aoci present: True (usable: True)")
    elif recon.get("has_aoci"):
        parts.append(".aoci present: True (usable: False; index empty - do NOT call aoci tools)")
    else:
        parts.append(".aoci present: False (usable: False)")
    git_status = str(recon.get("git_status") or "").strip()
    parts.append(f"git status -s -uno:\n{git_status}" if git_status else "git status -s -uno: (clean)")
    agents_head = str(recon.get("agents_md_head") or "").strip()
    if agents_head:
        parts.append(f"AGENTS.md (first 40 lines):\n{agents_head}")
    return "\n\n".join(parts)


def _get_repo_diff_summary(repo: Path) -> str:
    return protocol.get_clean_git_diff_summary(repo)


def build_blueprint_prompt_parts(
    repo: Path | str | None,
    goal: str,
    max_phases: int,
    recon_text: str = "",
    revision_feedback: str = "",
    previous_blueprint: str = "",
    *,
    run_id: str | None = None,
    timestamp: str | None = None,
    aoci_usable: bool = False,
    has_aoci: bool = False,
) -> dict[str, str]:
    if aoci_usable:
        explore_note = (
            "When exploring the repository, prefer aoci for focused sampling and targeted inspection "
            "instead of reading the entire codebase end-to-end; take the time needed for an accurate blueprint without rushing."
        )
    elif has_aoci:
        explore_note = (
            "Do NOT call aoci tools (index is empty). Use targeted directory/file reads "
            "instead of reading the entire codebase end-to-end."
        )
    else:
        explore_note = (
            "Use targeted directory/file reads instead of reading the entire codebase end-to-end; "
            "take the time needed for an accurate blueprint without rushing."
        )
    static_prefix = _build_static_prefix(repo, "blueprint", include_research_policy=True)
    volatile = [
        f"Run ID: {run_id or ''}",
        f"Timestamp: {timestamp or protocol.utc_now_iso()}",
        (
            "Return STRICT JSON matching "
            '{"blueprint_markdown": "# Blueprint ...", "phases": [{"id": "P1", "title": "...", '
            '"scope": "...", "interfaces": "...", "verification": "...", "tier": "light|standard|heavy"}]}.'
        ),
        (
            f"Maximum phases: {max_phases}. In blueprint_markdown cover: overall architecture, "
            "tech stack / design style & benchmark references, P1..Pn scope/interface contracts/verification commands, "
            f"key assumptions and open questions. {explore_note} Do not modify any files."
        ),
    ]
    if recon_text:
        volatile.append(recon_text)
    if previous_blueprint and revision_feedback:
        volatile.append(f"PREVIOUS BLUEPRINT:\n{previous_blueprint[:4000]}")
        volatile.append(f"HUMAN REVISION FEEDBACK (MUST ADDRESS):\n{revision_feedback}")
    volatile.append(f"GOAL:\n{goal}")
    return _compose_prompt_parts(static_prefix, volatile)


def _build_blueprint_prompt(
    goal: str,
    max_phases: int,
    recon_text: str = "",
    revision_feedback: str = "",
    previous_blueprint: str = "",
    *,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    repo: Path | str | None = None,
    run_id: str | None = None,
    timestamp: str | None = None,
) -> str:
    return (
        build_blueprint_prompt_parts(
            repo,
            goal,
            max_phases,
            recon_text,
            revision_feedback,
            previous_blueprint,
            run_id=run_id,
            timestamp=timestamp,
            aoci_usable=aoci_usable,
            has_aoci=has_aoci,
        )["prompt"]
        + "\n"
    )


def build_planner_prompt_parts(
    repo: Path | str | None,
    goal: str,
    max_tasks: int,
    recon_text: str = "",
    phase_context: str = "",
    handoff_text: str = "",
    *,
    run_id: str | None = None,
    timestamp: str | None = None,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    phase_mode: str = "",
    web_plan_text: str = "",
) -> dict[str, str]:
    static_prefix = _build_static_prefix(
        repo,
        "planner",
        include_research_policy=True,
        extra_fixed_blocks=[
            "Return STRICT JSON matching "
            '{"tasks": [{"id": "T1", "title": "...", "instructions": "...", "acceptance": "...", '
            '"tier": "light|standard|heavy", "tier_reason": "...", '
            '"target_files": ["path/a.py"], "verify_cmds": ["pytest -q --tb=short tests/test_a.py"]}]}.'
        ],
    )
    aoci_note = " Do NOT call aoci tools (index is empty)." if (has_aoci and not aoci_usable) else ""
    single_constraint = ""
    if str(phase_mode or "").strip().lower() == "single":
        single_constraint = (
            f" SINGLE-MODE COARSE SPLITTING CONSTRAINT (single_max_tasks={max_tasks}): "
            f"按可独立机验的垂直切片合并拆单，总任务数不超过 {max_tasks}（严禁 1 个小文件拆 1 单）。"
        )
    volatile = [
        f"Run ID: {run_id or ''}",
        f"Timestamp: {timestamp or protocol.utc_now_iso()}",
        (
            f"Maximum tasks: {max_tasks}.{single_constraint} Group each task at high cohesion (typically 2-4 core files per task: "
            "neither too big to snowball 50+ turns nor too fragmented). "
            "Always populate `target_files` with exact repo-relative paths. "
            "Optionally provide safe single-command `verify_cmds` (no &&, ||, ;, |, >, <, $, backticks; "
            "allowed prefixes: python/python3/pytest/ruff/ty/npm/npx/node/vitest/cargo/go). "
            "Assign each task tier carefully "
            "(light=simple/docs/small edits, standard=normal features/tests, heavy=complex/multi-module/risky)."
            f"{aoci_note} Do not modify any files."
        ),
    ]
    if recon_text:
        volatile.append(recon_text)
    if web_plan_text:
        volatile.append(
            "WEB ADVISOR SELF-CRITIQUED PLAN (verify against real repo files before finalizing tasks):\n"
            + str(web_plan_text)[:6000]
        )
    if phase_context:
        volatile.append(f"CURRENT PHASE BLUEPRINT:\n{phase_context}")
    if handoff_text:
        volatile.append(f"PREVIOUS PHASE HANDOFF:\n{handoff_text}")
    volatile.append(f"GOAL:\n{goal}")
    return _compose_prompt_parts(static_prefix, volatile)


def _build_planner_prompt(
    goal: str,
    max_tasks: int,
    recon_text: str = "",
    phase_context: str = "",
    handoff_text: str = "",
    *,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    repo: Path | str | None = None,
    run_id: str | None = None,
    timestamp: str | None = None,
    phase_mode: str = "",
    web_plan_text: str = "",
) -> str:
    return (
        build_planner_prompt_parts(
            repo,
            goal,
            max_tasks,
            recon_text,
            phase_context,
            handoff_text,
            run_id=run_id,
            timestamp=timestamp,
            aoci_usable=aoci_usable,
            has_aoci=has_aoci,
            phase_mode=phase_mode,
            web_plan_text=web_plan_text,
        )["prompt"]
        + "\n"
    )


def _format_profile_log(profile: dict, prev_tier: str | None = None) -> str:
    cur_tier = str(profile.get("tier") or "standard")
    tier_str = f"{prev_tier}->{cur_tier}" if prev_tier and prev_tier != cur_tier else cur_tier
    effort = str(profile.get("effort") or "default")
    model = str(profile.get("model") or "auto")
    return f"tier={tier_str}, effort={effort}, model={model}"


def _build_final_verify_prompt(
    state: dict,
    diff_summary: str,
    *,
    diff_context_block: str = "",
    web_pre_review_text: str = "",
) -> str:
    task_lines = [
        f"- {t.get('id')}: {t.get('title')} [status={t.get('status')}, rounds={t.get('rounds_used', 0)}]"
        for t in state.get("tasks", [])
    ]
    directives = state.get("active_human_directives") or []
    dir_lines = [
        f"- {d.get('id')}: {d.get('text')} [covered={bool(d.get('covered'))}]"
        for d in directives
    ]
    parts = [
        "You are the read-only Reviewer performing FINAL_VERIFY before delivery.",
        f"GOAL:\n{state.get('goal', '')}",
        "TASKS:\n" + ("\n".join(task_lines) if task_lines else "(none)"),
        "HUMAN DIRECTIVES:\n" + ("\n".join(dir_lines) if dir_lines else "(none)"),
        f"Git diff summary:\n{diff_summary}",
    ]
    if diff_context_block:
        parts.append(diff_context_block)
    if web_pre_review_text:
        parts.append(
            "WEB ADVISOR PRE-REVIEW FINDINGS (advisory; real source & test exit codes keep final veto):\n"
            + str(web_pre_review_text)[:4000]
        )
    parts.append(
        "Verify modified files, key validation results, and requirement coverage across the full goal. "
        "Respond with a line starting with `VERDICT: APPROVE`, `VERDICT: REVISE`, or `VERDICT: NEED_HUMAN`, "
        "followed by a concise verification summary and any uncovered items or residual risks."
    )
    return "\n\n".join(parts)


def build_final_report(state: dict, final_verify: dict, diff_summary: str) -> str:
    task_rows = [
        f"- **{t.get('id')}** ({t.get('status')}, rounds={t.get('rounds_used', 0)}): {t.get('title')}"
        for t in state.get("tasks", [])
    ]
    uncovered = _get_uncovered_directives(state)
    risks: list[str] = []
    if uncovered:
        for d in uncovered:
            risks.append(f"- Uncovered human directive {d.get('id')}: {d.get('text')}")
    fv_warning = str(final_verify.get("warning") or "").strip()
    if fv_warning:
        risks.append(f"- {fv_warning}")
    fv_verdict = str(final_verify.get("verdict") or "APPROVE")
    fv_text = str(final_verify.get("text") or "All planned tasks approved.").strip()

    lines = [
        "# FINAL REPORT",
        "",
        "## Final Status",
        f"- Status: `{state.get('status', 'DONE')}`",
        f"- Completed at: `{protocol.utc_now_iso()}`",
        f"- FINAL_VERIFY verdict: `{fv_verdict}` (rounds: {final_verify.get('rounds', 1)})",
        "",
        "## Goal",
        str(state.get("goal", "")),
        "",
        "## Tasks",
        *(task_rows if task_rows else ["- (none)"]),
        "",
        "## Modified Files",
        "```text",
        diff_summary or "(no git changes)",
        "```",
        "",
        "## Verification Summary",
        fv_text,
        "",
        "## Uncovered Items & Residual Risks",
        *(risks if risks else ["- None reported."]),
        "",
    ]
    return "\n".join(lines)


def _play_completion_chime() -> None:
    """Play a double-short completion tone distinct from NEED_HUMAN's single bell."""
    if os.environ.get("AGY_TEAM_MUTE_CHIME") == "1":
        return
    try:
        if sys.platform == "win32":
            import winsound

            winsound.Beep(880, 120)
            time.sleep(0.08)
            winsound.Beep(1175, 140)
        else:
            sys.stdout.write("\a")
            sys.stdout.flush()
            time.sleep(0.15)
            sys.stdout.write("\a")
            sys.stdout.flush()
    except Exception:
        pass


def _classify_infra_retry(report: dict | None) -> str:
    """Return non-empty reason when a failure is infrastructure/transient rather than code quality."""
    if report is None:
        return "worker_timeout"
    exit_code = int(report.get("exit_code", 1))
    raw_error = str(report.get("raw_error") or "")
    if _is_infra_quota_error(raw_error):
        return "quota_429"
    low = raw_error.lower()
    if exit_code == 124 or "idle_timeout" in low or "timed out waiting for agy" in low:
        return "idle_timeout"
    if not report.get("conversation_id") and exit_code != 0:
        return "cli_startup_error"
    return ""


def _strip_readonly_or_preserve_clauses(text: str) -> str:
    """Drop read-only/prohibit-edit/preserve spans so red-line statements do not false-trigger high_risk."""
    if not text:
        return ""
    cleaned_parts: list[str] = []
    for raw_clause in _SECURITY_CLAUSE_SPLIT_RE.split(text):
        clause = raw_clause.strip()
        if not clause:
            continue
        m_prefix = _READONLY_PREFIX_RE.search(clause)
        if m_prefix is not None:
            clause = clause[: m_prefix.start()].strip()
            if not clause:
                continue
        if _READONLY_SUFFIX_RE.search(clause) and not _SECURITY_MODIFY_VERB_RE.search(clause):
            continue
        cleaned_parts.append(clause)
    return "\n".join(cleaned_parts)


def _extract_changed_files_from_code_report(code_report: dict | None) -> list[str]:
    """Extract normalized repo-relative changed file paths from task_diff and diff_stat."""
    if not isinstance(code_report, dict):
        return []
    found: list[str] = []

    def _add(path_str: str) -> None:
        cleaned = path_str.strip().strip('"').replace("\\", "/")
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned or cleaned == "/dev/null":
            return
        if cleaned not in found:
            found.append(cleaned)

    raw_files_changed = code_report.get("files_changed")
    if isinstance(raw_files_changed, list):
        for item in raw_files_changed:
            if isinstance(item, str):
                _add(item)

    task_diff = str(code_report.get("task_diff") or "")
    for line in task_diff.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4 and parts[3].startswith("b/"):
                _add(parts[3][2:])
        elif line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/"):
                _add(target[2:])

    diff_stat = str(code_report.get("diff_stat") or "")
    section = ""
    for line in diff_stat.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].lower()
            continue
        if stripped.startswith("... (truncated"):
            continue
        if section.startswith("status"):
            if len(line) >= 4:
                path_part = line[3:].strip()
                if " -> " in path_part:
                    path_part = path_part.split(" -> ", 1)[1].strip()
                _add(path_part)
        elif section.startswith("diff") and " | " in stripped:
            _add(stripped.split(" | ", 1)[0].strip())
    return found


_LANE_AGY_SENSITIVE_RE = re.compile(
    r"(?:\b(?:auth|oidc|oauth|jwt|csrf|security|session|cookie|token|secret|credential|"
    r"rate[\s_-]?limit|migration|schema|database|sql|permission|rbac|rls|crypto|"
    r"admin_guard|deploy|production|core|architecture|concurrency|race|memory\s+leak)\b"
    r"|安全|认证|鉴权|权限|加密|迁移|数据库|核心|架构|生产|并发)",
    re.IGNORECASE,
)
_LANE_OPENCODE_RE = re.compile(
    r"(?:\b(?:docs?|documentation|readme|changelog|comment|comments|typo|spelling|"
    r"unit\s+tests?|tests?|test\s+coverage|add\s+tests?|fixtures?|snapshot|"
    r"boilerplate|format|formatting|config|configuration|yaml|json|toml|"
    r"offline\s+audit|audit|report|inventory|typing|type\s+hints?)\b"
    r"|文档|说明|注释|单测|单元测试|测试|配置|样板|格式化|离线审计|审计)",
    re.IGNORECASE,
)


def suggest_execution_lane(task_text: str, is_high_risk: bool = False) -> str:
    """Pure rule-based informational lane hint (never launches external processes or LLM)."""
    text = str(task_text or "")
    if is_high_risk:
        return "agy-team"
    if _LANE_AGY_SENSITIVE_RE.search(text):
        return "agy-team"
    if _LANE_OPENCODE_RE.search(text):
        return "opencode"
    return "agy-team"


def _is_security_or_high_risk_task(task: dict, *, changed_files: list[str] | None = None) -> bool:
    """Detect tasks touching auth/security/rate-limiting/atomicity that warrant heavy/xhigh review."""
    if bool(task.get("high_risk")):
        return True
    if changed_files:
        for path in changed_files:
            norm = str(path or "").strip().replace("\\", "/")
            if norm and _SECURITY_FILE_RE.search(norm):
                return True
    raw_text = "\n".join(str(task.get(k) or "") for k in ("title", "instructions"))
    cleaned = _strip_readonly_or_preserve_clauses(raw_text)
    if not cleaned:
        return False
    if _SECURITY_RISK_EN_RE.search(cleaned):
        return True
    return any(tok in cleaned for tok in _SECURITY_RISK_ZH_TOKENS)


COORDINATE_READ_RULE = (
    "COORDINATE-FIRST RULE: If the target repo has `.aoci/` or the task already gives "
    "file:line coordinates, read only the minimal slice at those coordinates and avoid\n"
    "blind rg searches or reading unrelated large files."
)

BUILTIN_CONCISE_CHECKLIST = "\n".join(
    [
        "BUILT-IN CONCISE CHECKLIST (applies unless the task explicitly overrides):",
        "1. Start from a failing test or explicit acceptance check; keep TDD evidence concise.",
        "2. Make the smallest scoped change; do not refactor unrelated stable modules.",
        "3. Preserve every existing baseline test; never delete or weaken assertions to pass.",
        "4. Run relevant tests/static checks synchronously; report real commands, exit codes and counts.",
        "5. Never fabricate or hide command output/exit codes; failures must remain visible.",
        "6. Keep security red lines intact: auth/OIDC, session cookies, CSRF/rate limits, path/SSRF boundaries.",
        "7. Never print or persist secrets, tokens, cookies, or private env values.",
        "8. Avoid new dependencies unless explicitly authorized; use the existing toolchain first.",
        "9. Prefer targeted reads/diffs over full-repository rereads; keep changes reviewable.",
        "10. State residual risks honestly and leave unrelated worktree changes untouched.",
        "11. 本检查单已覆盖常规核心规范，除显式指定外无需 read_file 外部 SKILL.md。",
    ]
)

_PROMPT_ROLE_RULES = {
    "code": "You are the Code worker. Implement only the scoped task, preserve unrelated work, and report real results.",
    "review": "You are the read-only Reviewer. Do not modify files; verify the diff and receipt first; return a clear VERDICT.",
    "planner": "You are the Commander planner. Produce an ordered, minimal task queue for the goal below.",
    "blueprint": "You are the Commander architect. Create a complete master blueprint before coding starts.",
}


def _load_repo_findings(repo: Path | str | None) -> str:
    if repo is None:
        return ""
    path = Path(repo) / ".agent_team" / "findings.md"
    try:
        if not path.is_file():
            return ""
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    if len(raw) > 1500:
        raw = raw[:1500].rstrip() + "\n[FINDINGS_TRUNCATED]"
    return "REPO FINDINGS MEMO (.agent_team/findings.md; authoritative local notes):\n" + raw


def _build_static_prefix(
    repo: Path | str | None,
    role_key: str,
    *,
    include_research_policy: bool = False,
    extra_fixed_blocks: list[str] | None = None,
) -> str:
    parts = [_PROMPT_ROLE_RULES[role_key]]
    if role_key == "code":
        parts.append(CODE_ANTI_BLOAT_POLICY)
    if include_research_policy:
        parts.append(RESEARCH_AND_BENCHMARK_POLICY)
    parts.append(CONCISE_SYNC_TEST_POLICY)
    parts.append(BUILTIN_CONCISE_CHECKLIST)
    parts.append(COORDINATE_READ_RULE)
    if extra_fixed_blocks:
        parts.extend(block for block in extra_fixed_blocks if block)
    findings = _load_repo_findings(repo)
    if findings:
        parts.append(findings)
    return "\n\n".join(parts)


def _compose_prompt_parts(static_prefix: str, volatile_parts: list[str]) -> dict[str, str]:
    volatile_suffix = "\n\n".join(part for part in volatile_parts if part)
    prompt = f"{static_prefix}\n\n{volatile_suffix}" if volatile_suffix else static_prefix
    return {
        "STATIC_PREFIX": static_prefix,
        "VOLATILE_SUFFIX": volatile_suffix,
        "prompt": prompt,
    }


def build_code_prompt_parts(
    repo: Path | str | None,
    task: dict,
    round_num: int,
    review_feedback: str,
    human_notes: list[str],
    *,
    run_id: str | None = None,
    timestamp: str | None = None,
    is_resume: bool = False,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    enable_ask_web: bool = False,
) -> dict[str, str]:
    static_prefix = _build_static_prefix(repo, "code")
    aoci_note = "Do NOT call aoci tools (index is empty)." if (has_aoci and not aoci_usable) else ""
    volatile: list[str] = [
        f"Run ID: {run_id or ''}",
        f"Timestamp: {timestamp or protocol.utc_now_iso()}",
        f"Task ID: {task['id']} (round {round_num})",
    ]
    if is_resume:
        if review_feedback:
            volatile.append(f"Previous review feedback / error to address:\n{review_feedback}")
        if human_notes:
            joined = "\n".join(f"- {note}" for note in human_notes)
            volatile.append(f"Human directives (HIGH PRIORITY):\n{joined}")
        if aoci_note:
            volatile.append(aoci_note)
        if enable_ask_web:
            volatile.append(web_advisor.ASK_WEB_PROTOCOL_NOTE)
        volatile.append("Apply the minimal fix cleanly, stay within task scope, and summarize changes and test results.")
    else:
        volatile.extend(
            [
                f"Title: {task['title']}",
                RESEARCH_AND_BENCHMARK_POLICY,
                f"Instructions:\n{task['instructions']}",
                f"Acceptance criteria:\n{task['acceptance']}",
            ]
        )
        targets = task.get("target_files") if isinstance(task.get("target_files"), list) else []
        if targets:
            volatile.append("Target files:\n" + "\n".join(f"- {p}" for p in targets))
        if aoci_note:
            volatile.append(aoci_note)
        if enable_ask_web:
            volatile.append(web_advisor.ASK_WEB_PROTOCOL_NOTE)
        if review_feedback:
            volatile.append(f"Previous review feedback to address:\n{review_feedback}")
        if human_notes:
            joined = "\n".join(f"- {note}" for note in human_notes)
            volatile.append(f"Human directives (HIGH PRIORITY):\n{joined}")
        volatile.append("Implement the task cleanly and summarize what you changed and test results.")
    return _compose_prompt_parts(static_prefix, volatile)


def _build_code_prompt(
    task: dict,
    round_num: int,
    review_feedback: str,
    human_notes: list[str],
    *,
    is_resume: bool = False,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    repo: Path | str | None = None,
    run_id: str | None = None,
    timestamp: str | None = None,
    enable_ask_web: bool = False,
) -> str:
    return build_code_prompt_parts(
        repo,
        task,
        round_num,
        review_feedback,
        human_notes,
        run_id=run_id,
        timestamp=timestamp,
        is_resume=is_resume,
        aoci_usable=aoci_usable,
        has_aoci=has_aoci,
        enable_ask_web=enable_ask_web,
    )["prompt"]


def build_review_prompt_parts(
    repo: Path | str | None,
    task: dict,
    round_num: int,
    code_report: dict,
    human_notes: list[str],
    *,
    run_id: str | None = None,
    timestamp: str | None = None,
    is_resume: bool = False,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    inline_diff_max_bytes: int | None = None,
    web_pre_review_text: str = "",
) -> dict[str, str]:
    static_prefix = _build_static_prefix(
        repo,
        "review",
        extra_fixed_blocks=[DIFF_FIRST_REVIEW_POLICY, REVIEW_ANTI_BLOAT_VETO_POLICY],
    )
    aoci_note = "Do NOT call aoci tools (index is empty)." if (has_aoci and not aoci_usable) else ""
    report_text = _cap_report_text(str(code_report.get("text") or ""), max_chars=4000)
    diff_stat = str(code_report.get("diff_stat") or "(no git changes)")
    verify_block = _format_verify_result_block(code_report.get("verify_result"))
    hygiene_block = _format_hygiene_result_block(code_report.get("hygiene_result"))
    task_diff = str(code_report.get("task_diff") or "").strip()
    eff_inline_max = inline_diff_max_bytes
    if eff_inline_max is None:
        if repo is not None:
            try:
                eff_inline_max = resolve_inline_diff_max_bytes(protocol.load_team_config(repo))
            except Exception:
                eff_inline_max = worker.DEFAULT_INLINE_DIFF_MAX_BYTES
        else:
            eff_inline_max = worker.DEFAULT_INLINE_DIFF_MAX_BYTES
    diff_ctx = worker.build_review_diff_context(
        repo,
        git_diff=task_diff,
        diff_file=code_report.get("diff_file"),
        files_changed=_extract_changed_files_from_code_report(code_report),
        inline_diff_max_bytes=eff_inline_max,
        fallback_diff_name=run_id or f"{task['id']}-r{round_num}",
    )
    volatile: list[str] = [
        f"You are the read-only Reviewer for task {task['id']} (round {round_num}).",
        f"Run ID: {run_id or ''}",
        f"Timestamp: {timestamp or protocol.utc_now_iso()}",
    ]
    if is_resume:
        volatile.extend(
            [
                "Re-verify the incremental fix against your previous REVISE items.",
                f"Updated code worker report:\n{report_text}",
                f"Incremental git diff summary:\n{diff_stat}",
            ]
        )
    else:
        volatile.extend(
            [
                f"Title: {task['title']}",
                f"Instructions:\n{task['instructions']}",
                f"Acceptance criteria:\n{task['acceptance']}",
                f"Code worker report:\n{report_text}",
                f"Git diff summary:\n{diff_stat}",
            ]
        )
    if verify_block:
        volatile.append(verify_block)
    if hygiene_block:
        volatile.append(hygiene_block)
    if diff_ctx["prompt_block"]:
        volatile.append(diff_ctx["prompt_block"])
    if web_pre_review_text:
        volatile.append(
            "WEB ADVISOR PRE-REVIEW FINDINGS (advisory; real source & test exit codes keep final veto):\n"
            + str(web_pre_review_text)[:4000]
        )
    if aoci_note:
        volatile.append(aoci_note)
    if human_notes:
        joined = "\n".join(f"- {note}" for note in human_notes)
        volatile.append(f"Human directives to enforce:\n{joined}")
    volatile.append(
        "Respond with a line starting with `VERDICT: APPROVE`, `VERDICT: REVISE`, "
        "or `VERDICT: NEED_HUMAN`, followed by concise actionable feedback."
    )
    return _compose_prompt_parts(static_prefix, volatile)


def _build_review_prompt(
    task: dict,
    round_num: int,
    code_report: dict,
    human_notes: list[str],
    *,
    is_resume: bool = False,
    aoci_usable: bool = False,
    has_aoci: bool = False,
    repo: Path | str | None = None,
    run_id: str | None = None,
    timestamp: str | None = None,
    inline_diff_max_bytes: int | None = None,
    web_pre_review_text: str = "",
) -> str:
    return build_review_prompt_parts(
        repo,
        task,
        round_num,
        code_report,
        human_notes,
        run_id=run_id,
        timestamp=timestamp,
        is_resume=is_resume,
        aoci_usable=aoci_usable,
        has_aoci=has_aoci,
        inline_diff_max_bytes=inline_diff_max_bytes,
        web_pre_review_text=web_pre_review_text,
    )["prompt"]


def _is_infra_quota_error(raw_error: str) -> bool:
    low = (raw_error or "").lower()
    return any(
        tok in low
        for tok in (
            "resource_exhausted",
            "code 429",
            "individual quota reached",
            "quota reached",
            "rate limit",
        )
    )


def _reload_team_config(repo: Path, team_cfg: dict) -> dict:
    """Reload team config from disk so updates take effect on subsequent dispatches."""
    try:
        return protocol.load_team_config(
            repo,
            preset=team_cfg.get("active_preset"),
            overrides=team_cfg.get("overrides"),
        )
    except Exception:
        return team_cfg


def _run_phase_task_round_loop(
    repo: Path,
    state: dict,
    task: dict,
    team_cfg: dict,
    args: argparse.Namespace,
    timeout_override: dict,
    *,
    reset_first_round: bool = False,
) -> tuple[str, str]:
    """Execute one task's code/review loop; returns (status, last_error_or_feedback)."""
    tid = task["id"]
    phase_id = str(state.get("current_phase_id") or "")
    recon_meta = state.get("recon") if isinstance(state.get("recon"), dict) else {}
    has_aoci = bool(recon_meta.get("has_aoci"))
    aoci_usable = bool(recon_meta.get("aoci_usable"))
    code_conv_id: str | None = None if reset_first_round else state["conversations"].get(tid)
    review_conv_id: str | None = None
    prev_review_profile_key: tuple[str, str, str] | None = None
    prev_review_directives: tuple[str, ...] = ()
    review_feedback = ""
    prev_code_tier: str | None = None
    consecutive_failures = 0
    quality_revise_count = 0
    verify_retries = 0
    web_discussion_rounds = 0
    web_rework_advice_used = False
    defer_cli_escalation = False
    last_code_retry_reason = ""
    task_high_risk = _is_security_or_high_risk_task(task)
    round_num = 1
    round_budget = max(1, int(args.max_rounds))
    hard_cap = round_budget + 6

    while round_num <= round_budget and round_num <= hard_cap:
        task["rounds_used"] = round_num
        task["quality_revise_count"] = quality_revise_count
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)

        inbox_res = poll_inbox_human(
            repo,
            state,
            non_interactive=args.non_interactive,
            poll=args.poll,
        )
        if inbox_res in ("HALT", "ABORT"):
            return (inbox_res, "halted by inbox")
        if inbox_res == "SKIP":
            task["status"] = "SKIPPED"
            protocol.save_state(repo, state)
            protocol.append_board(repo, "commander", f"[SKIP] {tid} skipped by human")
            return ("SKIP", "")

        uncovered = _get_uncovered_directives(state)
        notes_for_code: list[str] = []
        for d in uncovered:
            injected = d.setdefault("injected_into", [])
            if tid not in injected:
                injected.append(tid)
            notes_for_code.append(str(d["text"]))
        if uncovered:
            state["updated_at"] = protocol.utc_now_iso()
            protocol.save_state(repo, state)

        active_cfg = _reload_team_config(repo, team_cfg)
        adv_cfg = web_advisor.resolve_web_advisor_config(active_cfg)
        budget_blocked, budget_reason = _check_budget_guard(repo, active_cfg, state, args)
        if budget_blocked:
            return ("HALT", budget_reason)
        active_session_mode = protocol.session_settings(active_cfg)["session_mode"]
        warn_calls_threshold = protocol._parse_nonneg_int(active_cfg.get("warn_calls_per_round"), 30)
        max_verify_retries = protocol._parse_nonneg_int(active_cfg.get("max_verify_retries"), 2)
        eff_revise_for_tier = max(0, quality_revise_count - 1) if defer_cli_escalation else quality_revise_count
        defer_cli_escalation = False
        code_profile = protocol.resolve_task_profile(
            active_cfg,
            "code",
            tier=task.get("tier"),
            round_num=round_num,
            overrides=timeout_override or None,
            quality_revise_count=eff_revise_for_tier,
        )
        code_profile["session_mode"] = active_session_mode
        code_profile_log = _format_profile_log(code_profile, prev_tier=prev_code_tier)
        prev_code_tier = code_profile["tier"]
        code_run_id = f"{tid}-r{round_num}-code"
        is_code_resume = bool(round_num > 1 and code_conv_id)
        code_reset_ctx = bool(reset_first_round and round_num == 1)
        code_prompt = ""
        if is_code_resume:
            stale_code, idle_s, last_ctx = _should_rebuild_stale_context(active_cfg, state, code_conv_id)
            if stale_code:
                protocol.append_board(
                    repo,
                    "commander",
                    f"[CACHE_STALE_REBUILD] {tid} role=code idle={idle_s}s ctx={last_ctx}; rebuilding compact session",
                )
                print(
                    f"[commander] stale cache rebuild for {code_run_id} (idle={idle_s}s ctx={last_ctx})",
                    flush=True,
                )
                code_conv_id = None
                is_code_resume = False
                code_reset_ctx = True
                diff_4kb = protocol.get_scoped_git_diff(repo, task.get("target_files"), max_bytes=4096, max_lines=120)
                code_prompt = _build_stale_rebuild_code_prompt(
                    task,
                    round_num,
                    review_feedback,
                    notes_for_code,
                    diff_4kb,
                    aoci_usable=aoci_usable,
                    has_aoci=has_aoci,
                    repo=repo,
                    run_id=code_run_id,
                    timestamp=protocol.utc_now_iso(),
                )
        if not code_prompt:
            code_prompt = _build_code_prompt(
                task,
                round_num,
                review_feedback,
                notes_for_code,
                is_resume=is_code_resume,
                aoci_usable=aoci_usable,
                has_aoci=has_aoci,
                repo=repo,
                run_id=code_run_id,
                timestamp=protocol.utc_now_iso(),
                enable_ask_web=bool(adv_cfg["enabled"] and adv_cfg["max_discussion_rounds"] > 0),
            )
        code_task = {
            "task_id": tid,
            "run_id": code_run_id,
            "role": "code",
            "round": round_num,
            "prompt": code_prompt,
            "target_files": list(task.get("target_files") or []),
            "verify_cmds": list(task.get("verify_cmds") or []),
            "resume_conversation_id": code_conv_id,
            "reset_context": code_reset_ctx,
            "execution_profile": code_profile,
            "session_mode": active_session_mode,
            "force_new_session": bool(task_high_risk),
            "timeout": code_profile["timeout"],
            "idle_timeout": code_profile["idle_timeout"],
            "created_at": protocol.utc_now_iso(),
        }
        protocol.write_task(repo, "code", code_task)
        _live_status_update(
            repo,
            state,
            task_id=tid,
            role="code",
            model=str(code_profile.get("model") or ""),
            state_source="orchestrator_inferred",
            human_action="等待模型响应",
            detail_target="",
            step_started_at=protocol.utc_now_iso(),
            step_elapsed_sec=0,
            event=f"dispatch {code_run_id}",
        )
        task_lane = str(task.get("lane_hint") or suggest_execution_lane(
            "\n".join((str(task.get("title") or ""), str(task.get("instructions") or ""), str(task.get("acceptance") or ""))),
            task_high_risk,
        ))
        protocol.append_board(
            repo,
            "commander",
            f"Dispatched {tid} r{round_num} to code (resume={code_conv_id or 'NEW'}, {code_profile_log}, lane_hint={task_lane})",
        )
        print(f"[commander] dispatched {code_run_id} (resume={code_conv_id or 'NEW'}, {code_profile_log})", flush=True)

        code_wait_timeout = (code_profile["timeout"] + 60) if code_profile["timeout"] > 0 else 0
        code_report, code_wait_err = _wait_for_report(
            repo,
            "code",
            code_run_id,
            args.poll,
            code_wait_timeout,
            task_id=tid,
            check_interval_sec=_resolve_check_interval(team_cfg, args),
        )
        if code_report is None:
            consecutive_failures += 1
            _record_usage(
                repo,
                phase=phase_id,
                task_id=tid,
                run_id=code_run_id,
                role="code",
                round_num=round_num,
                profile=code_profile,
                status="ERROR",
                usage={},
                is_retry=round_num > 1,
                retry_reason="worker_timeout",
            )
            last_code_retry_reason = "worker_timeout"
            decision = trigger_need_human(
                repo,
                state,
                code_wait_err or f"Timeout waiting for code report {code_run_id}",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, f"timeout on {code_run_id}")
            if round_num >= round_budget and round_budget < hard_cap:
                round_budget += 1
            round_num += 1
            continue

        if code_report.get("conversation_id"):
            code_conv_id = str(code_report["conversation_id"])
            state["conversations"][tid] = code_conv_id
            _update_conv_meta(state, code_conv_id, code_report.get("usage"))
            protocol.save_state(repo, state)

        code_ok = code_report.get("status") == "DONE" and code_report.get("exit_code", 1) == 0
        code_infra_reason = "" if code_ok else _classify_infra_retry(code_report)
        _record_usage(
            repo,
            phase=phase_id,
            task_id=tid,
            run_id=code_run_id,
            role="code",
            round_num=round_num,
            profile=code_report.get("execution_profile") or code_profile,
            status=str(code_report.get("status") or ("DONE" if code_ok else "ERROR")),
            usage=code_report.get("usage"),
            is_retry=bool(round_num > 1 or last_code_retry_reason),
            retry_reason=code_infra_reason or last_code_retry_reason,
            conversation_id=code_report.get("conversation_id"),
            warn_calls_threshold=warn_calls_threshold,
        )

        code_text = str(code_report.get("text") or "")
        code_hits = detect_high_risk_matches(code_text)
        if code_hits:
            decision = trigger_need_human(
                repo,
                state,
                format_high_risk_reason(f"code report {code_run_id}", code_hits),
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, "high risk in code report")

        if not code_ok:
            consecutive_failures += 1
            err_msg = str(code_report.get("raw_error") or "unknown code worker error")
            if code_infra_reason and round_budget < hard_cap:
                round_budget += 1
                protocol.append_board(
                    repo,
                    "commander",
                    f"[INFRA_RETRY] {code_run_id} reason={code_infra_reason}; exempting from revision budget & escalation (budget={round_budget})",
                )
            last_code_retry_reason = code_infra_reason or "code_error"
            if consecutive_failures >= 2 or round_num >= round_budget:
                decision = trigger_need_human(
                    repo,
                    state,
                    f"Code worker failure on {code_run_id} (consecutive={consecutive_failures}): {err_msg[:200]}",
                    non_interactive=args.non_interactive,
                    poll=args.poll,
                )
                if decision in ("HALT", "ABORT", "SKIP"):
                    if decision == "SKIP":
                        task["status"] = "SKIPPED"
                        protocol.save_state(repo, state)
                    return (decision, err_msg)
                if round_num >= round_budget and round_budget < hard_cap:
                    round_budget += 1
                round_num += 1
                continue
            review_feedback = f"Previous code attempt failed ({last_code_retry_reason}): {err_msg[:300]}"
            if not code_infra_reason and not web_rework_advice_used:
                web_advice, used_web = _maybe_run_web_rework_advisor(
                    repo,
                    state,
                    task,
                    active_cfg,
                    review_feedback,
                    code_report,
                    stage=f"{tid}:code_error",
                )
                if used_web and web_advice:
                    web_rework_advice_used = True
                    defer_cli_escalation = True
                    review_feedback = f"{review_feedback}\n\nWEB ADVISOR REWORK GUIDANCE:\n{web_advice[:3000]}"
            round_num += 1
            continue
        consecutive_failures = 0
        last_code_retry_reason = ""

        # Hook 2: Bounded [ASK_WEB]...[/ASK_WEB] discussion interception
        ask_web_qs = web_advisor.extract_ask_web_questions(code_text)
        if ask_web_qs and adv_cfg["enabled"] and adv_cfg["max_discussion_rounds"] > 0:
            if web_discussion_rounds < adv_cfg["max_discussion_rounds"]:
                q_payload = "\n\n".join(ask_web_qs)
                task_chat_url = str(task.get("web_chat_url") or state.get("web_advisor_chat_url") or "") or None
                ask_res = web_advisor.ask_web(
                    f"Task {tid} ({task.get('title', '')}) question:\n{q_payload}",
                    new_chat=(task_chat_url is None),
                    chat_url=task_chat_url,
                    cfg=adv_cfg,
                    repo=repo,
                    stage=f"{tid}:ask_web",
                    round_num=web_discussion_rounds + 1,
                    timeout_sec=web_advisor.resolve_stage_timeout(adv_cfg, stage="ask_web"),
                )
                if ask_res.get("available") and ask_res.get("text"):
                    web_discussion_rounds += 1
                    if ask_res.get("chat_url"):
                        task["web_chat_url"] = str(ask_res["chat_url"])
                        protocol.save_state(repo, state)
                    protocol.append_board(
                        repo,
                        "commander",
                        f"[WEB_ADVISOR:ASK] {tid} round={web_discussion_rounds}/{adv_cfg['max_discussion_rounds']}",
                    )
                    review_feedback = (
                        f"WEB ADVISOR ANSWER (round {web_discussion_rounds}/{adv_cfg['max_discussion_rounds']}):\n"
                        f"{ask_res['text'][:4000]}\n\nProceed with concrete implementation now."
                    )
                    if round_num >= round_budget and round_budget < hard_cap:
                        round_budget += 1
                    round_num += 1
                    continue
                protocol.append_board(
                    repo,
                    "commander",
                    f"[WEB_ADVISOR:FALLBACK] stage={tid}:ask_web status={ask_res.get('status')} fallback={adv_cfg['fallback_on_unavailable']}",
                )
            else:
                protocol.append_board(
                    repo,
                    "commander",
                    f"[WEB_ADVISOR:CONVERGE] {tid} reached max_discussion_rounds={adv_cfg['max_discussion_rounds']}; forcing convergence",
                )
                review_feedback = (
                    f"WEB ADVISOR DISCUSSION CAP REACHED ({adv_cfg['max_discussion_rounds']} rounds). "
                    "Do NOT emit [ASK_WEB] again; finalize the implementation directly."
                )
                if round_num < round_budget:
                    round_num += 1
                    continue

        # Local Python verification gate: fail fast back to Code without wasting a Review call.
        # Missing executables (status == "not_found") are environment issues: stop in NEED_HUMAN without retrying Code.
        verify_result = code_report.get("verify_result")
        if isinstance(verify_result, dict) and verify_result.get("ran") and not verify_result.get("passed"):
            v_cmds = verify_result.get("commands") if isinstance(verify_result.get("commands"), list) else []
            not_found_cmds = [c for c in v_cmds if isinstance(c, dict) and c.get("status") == "not_found"]
            real_fail_cmds = [c for c in v_cmds if isinstance(c, dict) and c.get("status") in ("failed", "timeout")]
            if not_found_cmds and not real_fail_cmds:
                missing_names = ", ".join(str(c.get("cmd") or "") for c in not_found_cmds)
                probed_bins = verify_result.get("probed_local_bins") if isinstance(verify_result.get("probed_local_bins"), list) else []
                probed_str = ", ".join(str(p) for p in probed_bins) if probed_bins else "none"
                missing_summary = f"missing={missing_names} | probed_local={probed_str}"
                protocol.append_board(
                    repo,
                    "commander",
                    f"[VERIFY_ENV_MISSING] {code_run_id} {missing_summary[:220]}",
                )
                print(
                    f"[commander] local verify gate env missing for {code_run_id}: {missing_summary[:220]}",
                    flush=True,
                )
                decision = trigger_need_human(
                    repo,
                    state,
                    f"Local verify gate missing executable(s) on {code_run_id}: {missing_summary[:260]}",
                    non_interactive=args.non_interactive,
                    poll=args.poll,
                )
                if decision in ("HALT", "ABORT", "SKIP"):
                    if decision == "SKIP":
                        task["status"] = "SKIPPED"
                        protocol.save_state(repo, state)
                    return (decision, missing_summary)
                if round_num >= round_budget and round_budget < hard_cap:
                    round_budget += 1
                review_feedback = (
                    f"LOCAL PYTHON VERIFY GATE ENV MISSING (resumed by human). "
                    f"Details: {missing_summary}"
                )
                last_code_retry_reason = "verify_env_missing"
                round_num += 1
                continue

            fail_summary = _format_verify_result_block(verify_result, include_header=False)
            if verify_retries < max_verify_retries:
                verify_retries += 1
                if round_num >= round_budget and round_budget < hard_cap:
                    round_budget += 1
                protocol.append_board(
                    repo,
                    "commander",
                    f"[VERIFY_FAIL] {code_run_id} local verify failed (retry {verify_retries}/{max_verify_retries}); returning to code without review",
                )
                print(
                    f"[commander] local verify gate failed for {code_run_id} ({verify_retries}/{max_verify_retries}); skipping review",
                    flush=True,
                )
                review_feedback = (
                    f"LOCAL PYTHON VERIFY GATE FAILED ({verify_retries}/{max_verify_retries}). "
                    f"Fix the failing checks directly:\n{fail_summary}"
                )
                last_code_retry_reason = "verify_retry"
                round_num += 1
                continue
            protocol.append_board(
                repo,
                "commander",
                f"[VERIFY_FAIL_CAP] {code_run_id} exceeded max_verify_retries={max_verify_retries}",
            )
            decision = trigger_need_human(
                repo,
                state,
                f"Local Python verify gate failed on {code_run_id} after {max_verify_retries} retries: {fail_summary[:200]}",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, fail_summary)
            if round_num >= round_budget and round_budget < hard_cap:
                round_budget += 1
            review_feedback = (
                f"LOCAL PYTHON VERIFY GATE FAILED (resumed by human). "
                f"Fix the failing checks directly:\n{fail_summary}"
            )
            last_code_retry_reason = "verify_retry"
            round_num += 1
            continue

        hygiene_result = code_report.get("hygiene_result")
        if isinstance(hygiene_result, dict) and hygiene_result.get("ran") and not hygiene_result.get("passed"):
            hygiene_summary = _format_hygiene_result_block(hygiene_result, include_header=False)
            if verify_retries < max_verify_retries:
                verify_retries += 1
                if round_num >= round_budget and round_budget < hard_cap:
                    round_budget += 1
                protocol.append_board(
                    repo,
                    "commander",
                    f"[HYGIENE_FAIL] {code_run_id} hygiene gate failed (retry {verify_retries}/{max_verify_retries}); returning to code without review",
                )
                print(
                    f"[commander] local hygiene gate failed for {code_run_id} ({verify_retries}/{max_verify_retries}); skipping review",
                    flush=True,
                )
                review_feedback = (
                    f"LOCAL PYTHON HYGIENE GATE FAILED ({verify_retries}/{max_verify_retries}). "
                    f"Fix the flagged dead code / simplify issues on changed Python files:\n{hygiene_summary}"
                )
                last_code_retry_reason = "hygiene_retry"
                round_num += 1
                continue
            protocol.append_board(
                repo,
                "commander",
                f"[HYGIENE_FAIL_CAP] {code_run_id} exceeded max_verify_retries={max_verify_retries}; escalating findings to review",
            )

        inbox_res = poll_inbox_human(repo, state, non_interactive=args.non_interactive, poll=args.poll)
        if inbox_res in ("HALT", "ABORT", "SKIP"):
            if inbox_res == "SKIP":
                task["status"] = "SKIPPED"
                protocol.save_state(repo, state)
            return (inbox_res, "")

        notes_for_review = [
            str(d["text"])
            for d in _get_uncovered_directives(state)
            if tid in d.get("injected_into", [])
        ]
        active_cfg = _reload_team_config(repo, team_cfg)
        changed_files = _extract_changed_files_from_code_report(code_report)
        if changed_files:
            task["files_changed"] = changed_files
        if code_report.get("diff_file"):
            task["diff_file"] = str(code_report.get("diff_file"))
        review_policy = resolve_review_policy(active_cfg, str(state.get("phase_mode") or "blueprint"))
        eff_task_tier = str(code_profile.get("tier") or task.get("tier") or "standard").strip().lower()
        if review_policy == "phase_end":
            task["status"] = "DONE"
            task["review_status"] = "deferred"
            task["last_summary"] = " ".join(code_text.split())[:350] or "Code completed (review deferred)."
            _mark_directives_covered_for_task(state, tid)
            state["updated_at"] = protocol.utc_now_iso()
            protocol.save_state(repo, state)
            protocol.append_board(
                repo,
                "commander",
                f"[CODE_DONE] {tid} completed in {round_num} round(s) review=deferred(policy=phase_end)",
            )
            return ("DONE", "review=deferred(policy=phase_end)")
        if review_policy == "milestone" and eff_task_tier in ("light", "standard"):
            task["status"] = "DONE"
            task["review_status"] = "skipped"
            task["last_summary"] = " ".join(code_text.split())[:350] or "Code completed (review skipped)."
            _mark_directives_covered_for_task(state, tid)
            state["updated_at"] = protocol.utc_now_iso()
            protocol.save_state(repo, state)
            protocol.append_board(
                repo,
                "commander",
                f"[CODE_DONE] {tid} completed in {round_num} round(s) review=skipped(policy=milestone)",
            )
            return ("DONE", "review=skipped(policy=milestone)")
        review_high_risk = task_high_risk or _is_security_or_high_risk_task(task, changed_files=changed_files)
        budget_blocked, budget_reason = _check_budget_guard(repo, active_cfg, state, args)
        if budget_blocked:
            return ("HALT", budget_reason)
        review_profile = protocol.resolve_task_profile(
            active_cfg,
            "review",
            tier=task.get("tier"),
            round_num=round_num,
            overrides=timeout_override or None,
            quality_revise_count=quality_revise_count,
            high_risk=review_high_risk,
        )
        review_profile["session_mode"] = active_session_mode
        inline_max_rev = resolve_inline_diff_max_bytes(active_cfg)
        rev_diff_ctx = worker.build_review_diff_context(
            repo,
            git_diff=str(code_report.get("task_diff") or ""),
            diff_file=code_report.get("diff_file"),
            files_changed=changed_files,
            inline_diff_max_bytes=inline_max_rev,
            fallback_diff_name=f"{tid}-r{round_num}-review",
        )
        web_pre_review_text, used_web_pre_review = _maybe_run_web_pre_review(
            repo,
            state,
            active_cfg,
            f"{tid}: {task.get('title', '')}",
            f"{task.get('instructions', '')}\nAcceptance: {task.get('acceptance', '')}",
            rev_diff_ctx.get("prompt_block") or "",
            stage=f"{tid}:pre_review",
            chat_url=str(task.get("web_chat_url") or "") or None,
        )
        if used_web_pre_review and not review_high_risk:
            review_profile = _resolve_light_profile(active_cfg, "review", review_profile, overrides=timeout_override or None)
        cur_rev_profile_key = (
            str(review_profile.get("tier") or ""),
            str(review_profile.get("model") or ""),
            str(review_profile.get("effort") or ""),
        )
        cur_rev_directives = tuple(notes_for_review)
        can_resume_review = bool(
            review_conv_id
            and quality_revise_count >= 1
            and cur_rev_profile_key == prev_review_profile_key
            and cur_rev_directives == prev_review_directives
        )
        if can_resume_review:
            stale_rev, rev_idle_s, rev_last_ctx = _should_rebuild_stale_context(active_cfg, state, review_conv_id)
            if stale_rev:
                protocol.append_board(
                    repo,
                    "commander",
                    f"[CACHE_STALE_REBUILD] {tid} role=review idle={rev_idle_s}s ctx={rev_last_ctx}; resetting to fresh review",
                )
                print(
                    f"[commander] stale cache rebuild for {tid} review (idle={rev_idle_s}s ctx={rev_last_ctx})",
                    flush=True,
                )
                can_resume_review = False
                review_conv_id = None
        review_profile_log = _format_profile_log(review_profile)
        review_run_id = f"{tid}-r{round_num}-review"
        review_task = {
            "task_id": tid,
            "run_id": review_run_id,
            "role": "review",
            "round": round_num,
            "prompt": _build_review_prompt(
                task,
                round_num,
                code_report,
                notes_for_review,
                is_resume=can_resume_review,
                aoci_usable=aoci_usable,
                has_aoci=has_aoci,
                repo=repo,
                run_id=review_run_id,
                timestamp=protocol.utc_now_iso(),
                inline_diff_max_bytes=inline_max_rev,
                web_pre_review_text=web_pre_review_text,
            ),
            "resume_conversation_id": review_conv_id if can_resume_review else None,
            "reset_context": not can_resume_review,
            "execution_profile": review_profile,
            "session_mode": active_session_mode,
            "force_new_session": bool(review_high_risk),
            "timeout": review_profile["timeout"],
            "idle_timeout": review_profile["idle_timeout"],
            "created_at": protocol.utc_now_iso(),
        }
        protocol.write_task(repo, "review", review_task)
        _live_status_update(
            repo,
            state,
            task_id=tid,
            role="review",
            model=str(review_profile.get("model") or ""),
            state_source="orchestrator_inferred",
            human_action="等待模型响应",
            detail_target="",
            step_started_at=protocol.utc_now_iso(),
            step_elapsed_sec=0,
            event=f"dispatch {review_run_id}",
        )
        task_lane = str(task.get("lane_hint") or suggest_execution_lane(
            "\n".join((str(task.get("title") or ""), str(task.get("instructions") or ""), str(task.get("acceptance") or ""))),
            review_high_risk,
        ))
        protocol.append_board(
            repo,
            "commander",
            f"Dispatched {tid} r{round_num} to review (resume={review_conv_id if can_resume_review else 'NEW'}, {review_profile_log}, lane_hint={task_lane})",
        )
        print(
            f"[commander] dispatched {review_run_id} (resume={review_conv_id if can_resume_review else 'NEW'}, {review_profile_log})",
            flush=True,
        )

        review_wait_timeout = (review_profile["timeout"] + 60) if review_profile["timeout"] > 0 else 0
        review_report, review_wait_err = _wait_for_report(
            repo,
            "review",
            review_run_id,
            args.poll,
            review_wait_timeout,
            task_id=tid,
            check_interval_sec=_resolve_check_interval(team_cfg, args),
        )
        if review_report is None:
            _record_usage(
                repo,
                phase=phase_id,
                task_id=tid,
                run_id=review_run_id,
                role="review",
                round_num=round_num,
                profile=review_profile,
                status="ERROR",
                usage={},
                is_retry=round_num > 1,
                retry_reason="worker_timeout",
            )
            decision = trigger_need_human(
                repo,
                state,
                review_wait_err or f"Timeout waiting for review report {review_run_id}",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, f"timeout on {review_run_id}")
            if round_num >= round_budget and round_budget < hard_cap:
                round_budget += 1
            round_num += 1
            continue

        if review_report.get("conversation_id"):
            review_conv_id = str(review_report["conversation_id"])
            prev_review_profile_key = cur_rev_profile_key
            prev_review_directives = cur_rev_directives
            _update_conv_meta(state, review_conv_id, review_report.get("usage"))
            protocol.save_state(repo, state)

        rev_ok = review_report.get("status") == "DONE" and review_report.get("exit_code", 1) == 0
        rev_infra_reason = "" if rev_ok else _classify_infra_retry(review_report)
        _record_usage(
            repo,
            phase=phase_id,
            task_id=tid,
            run_id=review_run_id,
            role="review",
            round_num=round_num,
            profile=review_report.get("execution_profile") or review_profile,
            status=str(review_report.get("status") or ("DONE" if rev_ok else "ERROR")),
            usage=review_report.get("usage"),
            is_retry=bool(quality_revise_count > 0 or rev_infra_reason),
            retry_reason=rev_infra_reason,
            conversation_id=review_report.get("conversation_id"),
            warn_calls_threshold=warn_calls_threshold,
        )

        review_text = str(review_report.get("text") or "")
        review_hits = detect_high_risk_matches(review_text)
        if review_hits:
            decision = trigger_need_human(
                repo,
                state,
                format_high_risk_reason(f"review report {review_run_id}", review_hits),
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, "high risk in review report")

        if not rev_ok:
            err_msg = str(review_report.get("raw_error") or "unknown review worker error")
            if rev_infra_reason and round_budget < hard_cap:
                round_budget += 1
                protocol.append_board(
                    repo,
                    "commander",
                    f"[INFRA_RETRY] {review_run_id} reason={rev_infra_reason}; exempting from revision budget & escalation (budget={round_budget})",
                )
            decision = trigger_need_human(
                repo,
                state,
                f"Review worker failure on {review_run_id}: {err_msg[:200]}",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, err_msg)
            if round_num >= round_budget and round_budget < hard_cap:
                round_budget += 1
            round_num += 1
            continue

        verdict, feedback = parse_review_verdict(review_text)
        print(f"[commander] review verdict for {tid} r{round_num}: {verdict}", flush=True)
        if verdict == "APPROVE":
            task["status"] = "DONE"
            compact = " ".join((feedback or code_text).split())[:350]
            task["last_summary"] = compact or "Approved."
            _mark_directives_covered_for_task(state, tid)
            state["updated_at"] = protocol.utc_now_iso()
            protocol.save_state(repo, state)
            protocol.append_board(repo, "commander", f"[APPROVE] {tid} completed in {round_num} round(s)")
            return ("DONE", feedback)
        if verdict == "NEED_HUMAN":
            decision = trigger_need_human(
                repo,
                state,
                f"Reviewer requested human input on {tid} r{round_num}: {feedback[:200]}",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, feedback)
            if decision == "APPROVE":
                task["status"] = "DONE"
                task["last_summary"] = " ".join((feedback or code_text).split())[:350] or "Approved by human."
                _mark_directives_covered_for_task(state, tid)
                state["updated_at"] = protocol.utc_now_iso()
                protocol.save_state(repo, state)
                protocol.append_board(repo, "commander", f"[APPROVE] {tid} overridden by human after r{round_num}")
                return ("DONE", feedback)
            review_feedback = feedback
            quality_revise_count += 1
            last_code_retry_reason = "revise"
            if round_num >= round_budget and round_budget < hard_cap:
                round_budget += 1
            round_num += 1
            continue

        review_feedback = feedback
        if not web_rework_advice_used:
            web_advice, used_web = _maybe_run_web_rework_advisor(
                repo,
                state,
                task,
                active_cfg,
                feedback,
                code_report,
                stage=f"{tid}:revise",
            )
            if used_web and web_advice:
                web_rework_advice_used = True
                defer_cli_escalation = True
                review_feedback = f"{feedback}\n\nWEB ADVISOR REWORK GUIDANCE:\n{web_advice[:3000]}"
        quality_revise_count += 1
        last_code_retry_reason = "revise"
        protocol.append_board(repo, "commander", f"[REVISE] {tid} r{round_num} sent back for rework (quality_revise={quality_revise_count})")
        if round_num >= round_budget:
            decision = trigger_need_human(
                repo,
                state,
                f"Max rounds ({round_budget}) exceeded on {tid}",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT", "SKIP"):
                if decision == "SKIP":
                    task["status"] = "SKIPPED"
                    protocol.save_state(repo, state)
                return (decision, feedback)
            if decision == "APPROVE":
                task["status"] = "DONE"
                task["last_summary"] = " ".join((feedback or code_text).split())[:350] or "Approved by human."
                _mark_directives_covered_for_task(state, tid)
                state["updated_at"] = protocol.utc_now_iso()
                protocol.save_state(repo, state)
                protocol.append_board(repo, "commander", f"[APPROVE] {tid} overridden by human after r{round_num}")
                return ("DONE", feedback)
            if round_budget < hard_cap:
                round_budget += 1
                protocol.append_board(
                    repo,
                    "commander",
                    f"[EXTRA_ROUND] {tid} granted r{round_num + 1} by human {decision}",
                )
        round_num += 1

    decision = trigger_need_human(
        repo,
        state,
        f"Hard round cap ({hard_cap}) exceeded on {tid}",
        non_interactive=args.non_interactive,
        poll=args.poll,
    )
    if decision == "SKIP":
        task["status"] = "SKIPPED"
        protocol.save_state(repo, state)
        return ("SKIP", review_feedback)
    if decision == "APPROVE":
        task["status"] = "DONE"
        _mark_directives_covered_for_task(state, tid)
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)
        return ("DONE", review_feedback)
    return ("HALT", review_feedback)


def _execute_final_verify_and_report(
    repo: Path,
    state: dict,
    team_cfg: dict,
    args: argparse.Namespace,
    timeout_override: dict,
    final_verify_rounds: int,
    latest_diff: str = "",
    phase_start_snapshot: dict[str, str] | None = None,
) -> tuple[int, str, dict]:
    """Run FINAL_VERIFY review; return (rc_or_neg1_for_rework, diff, info)."""
    latest_diff = _get_repo_diff_summary(repo)
    active_cfg = _reload_team_config(repo, team_cfg)
    inline_max = resolve_inline_diff_max_bytes(active_cfg)
    snap_files: list[str] = []
    snap_diff_file = ""
    if phase_start_snapshot is not None:
        snap_files, snap_diff = worker.compute_snapshot_diff(
            phase_start_snapshot, worker.capture_workspace_snapshot(repo)
        )
        if snap_diff:
            saved = worker.write_snapshot_diff_file(repo, f"FINAL_VERIFY-r{final_verify_rounds}", snap_diff)
            try:
                snap_diff_file = saved.resolve().relative_to(repo).as_posix()
            except ValueError:
                snap_diff_file = str(saved)
    git_full_diff = protocol.get_scoped_git_diff(repo, None, max_bytes=inline_max + 4096, max_lines=600)
    fv_diff_ctx = worker.build_review_diff_context(
        repo,
        git_diff=git_full_diff,
        diff_file=snap_diff_file,
        files_changed=snap_files,
        inline_diff_max_bytes=inline_max,
        fallback_diff_name=f"FINAL_VERIFY-r{final_verify_rounds}",
    )
    if (not latest_diff or latest_diff.strip() == "(no git changes)") and fv_diff_ctx["files_changed"]:
        latest_diff = "\n".join(f"M {p}" for p in fv_diff_ctx["files_changed"])
    fv_profile = protocol.resolve_task_profile(
        active_cfg,
        "review",
        tier="heavy",
        round_num=final_verify_rounds,
        overrides=timeout_override or None,
    )
    fv_session_mode = protocol.session_settings(active_cfg)["session_mode"]
    fv_profile["session_mode"] = fv_session_mode
    fv_web_pre_review, fv_used_web = _maybe_run_web_pre_review(
        repo,
        state,
        active_cfg,
        "FINAL_VERIFY",
        str(state.get("goal") or ""),
        fv_diff_ctx.get("prompt_block") or "",
        stage=f"FINAL_VERIFY-r{final_verify_rounds}",
        chat_url=str(state.get("web_advisor_chat_url") or "") or None,
    )
    if fv_used_web:
        fv_profile = _resolve_light_profile(active_cfg, "review", fv_profile, overrides=timeout_override or None)
    fv_profile_log = _format_profile_log(fv_profile)
    fv_run_id = f"FINAL_VERIFY-r{final_verify_rounds}-review"
    fv_task = {
        "task_id": "FINAL_VERIFY",
        "run_id": fv_run_id,
        "role": "review",
        "round": final_verify_rounds,
        "prompt": _build_final_verify_prompt(
            state,
            latest_diff,
            diff_context_block=fv_diff_ctx["prompt_block"],
            web_pre_review_text=fv_web_pre_review,
        ),
        "resume_conversation_id": None,
        "reset_context": True,
        "execution_profile": fv_profile,
        "session_mode": fv_session_mode,
        "force_new_session": True,
        "timeout": fv_profile["timeout"],
        "idle_timeout": fv_profile["idle_timeout"],
        "created_at": protocol.utc_now_iso(),
    }
    protocol.write_task(repo, "review", fv_task)
    _live_status_update(
        repo,
        state,
        phase="FINAL_VERIFY",
        phase_progress=f"round {final_verify_rounds}",
        task_id="FINAL_VERIFY",
        role="review",
        model=str(fv_profile.get("model") or ""),
        state_source="orchestrator_inferred",
        human_action="等待模型响应",
        detail_target="",
        step_started_at=protocol.utc_now_iso(),
        step_elapsed_sec=0,
        event=f"dispatch {fv_run_id}",
    )
    protocol.append_board(repo, "commander", f"Dispatched FINAL_VERIFY r{final_verify_rounds} to review ({fv_profile_log})")
    print(f"[commander] dispatched {fv_run_id} ({fv_profile_log})", flush=True)

    fv_wait_timeout = (fv_profile["timeout"] + 60) if fv_profile["timeout"] > 0 else 0
    fv_report, fv_wait_err = _wait_for_report(
        repo,
        "review",
        fv_run_id,
        args.poll,
        fv_wait_timeout,
        task_id="FINAL_VERIFY",
        check_interval_sec=_resolve_check_interval(team_cfg, args),
    )
    if fv_report is None:
        _record_usage(
            repo,
            phase="FINAL",
            task_id="FINAL_VERIFY",
            run_id=fv_run_id,
            role="final_verify",
            round_num=final_verify_rounds,
            profile=fv_profile,
            status="ERROR",
            usage={},
            is_retry=final_verify_rounds > 1,
            retry_reason="worker_timeout",
        )
        decision = trigger_need_human(
            repo,
            state,
            fv_wait_err or f"Timeout waiting for FINAL_VERIFY report {fv_run_id}",
            non_interactive=args.non_interactive,
            poll=args.poll,
        )
        if decision in ("HALT", "ABORT"):
            return (2, latest_diff, {})
        return (0, latest_diff, {"verdict": "SKIPPED", "rounds": final_verify_rounds, "text": fv_wait_err or "FINAL_VERIFY timed out.", "warning": fv_wait_err or "FINAL_VERIFY timed out."})

    fv_ok = fv_report.get("status") == "DONE" and fv_report.get("exit_code", 1) == 0
    _record_usage(
        repo,
        phase="FINAL",
        task_id="FINAL_VERIFY",
        run_id=fv_run_id,
        role="final_verify",
        round_num=final_verify_rounds,
        profile=fv_report.get("execution_profile") or fv_profile,
        status=str(fv_report.get("status") or ("DONE" if fv_ok else "ERROR")),
        usage=fv_report.get("usage"),
        is_retry=final_verify_rounds > 1,
        retry_reason="" if fv_ok else (_classify_infra_retry(fv_report) or "final_verify_error"),
        conversation_id=fv_report.get("conversation_id"),
    )

    fv_text = str(fv_report.get("text") or "")
    fv_hits = detect_high_risk_matches(fv_text)
    if fv_hits:
        decision = trigger_need_human(
            repo,
            state,
            format_high_risk_reason(f"FINAL_VERIFY report {fv_run_id}", fv_hits),
            non_interactive=args.non_interactive,
            poll=args.poll,
        )
        if decision in ("HALT", "ABORT"):
            return (2, latest_diff, {})

    if fv_report.get("status") != "DONE" or fv_report.get("exit_code", 1) != 0:
        err_msg = str(fv_report.get("raw_error") or "unknown FINAL_VERIFY error")
        decision = trigger_need_human(
            repo,
            state,
            f"FINAL_VERIFY worker failure on {fv_run_id}: {err_msg[:200]}",
            non_interactive=args.non_interactive,
            poll=args.poll,
        )
        if decision in ("HALT", "ABORT"):
            return (2, latest_diff, {})
        return (0, latest_diff, {"verdict": "SKIPPED", "rounds": final_verify_rounds, "text": fv_text or err_msg, "warning": "FINAL_VERIFY failed and was skipped."})

    fv_verdict, fv_feedback = parse_review_verdict(fv_text, strict=True)
    print(f"[commander] FINAL_VERIFY r{final_verify_rounds} verdict: {fv_verdict}", flush=True)
    if fv_verdict == "APPROVE":
        protocol.append_board(repo, "commander", f"[FINAL_VERIFY:APPROVE] passed on round {final_verify_rounds}")
        return (0, latest_diff, {"verdict": "APPROVE", "rounds": final_verify_rounds, "text": fv_text})
    if fv_verdict == "NEED_HUMAN":
        decision = trigger_need_human(
            repo,
            state,
            f"FINAL_VERIFY requested human input (r{final_verify_rounds}): {fv_feedback[:200]}",
            non_interactive=args.non_interactive,
            poll=args.poll,
        )
        if decision in ("HALT", "ABORT"):
            return (2, latest_diff, {})
        return (0, latest_diff, {"verdict": decision, "rounds": final_verify_rounds, "text": fv_text, "warning": "FINAL_VERIFY resolved via human override."})

    protocol.append_board(repo, "commander", f"[FINAL_VERIFY:REVISE] round {final_verify_rounds} found gaps")
    return (-1, latest_diff, {"verdict": "REVISE", "rounds": final_verify_rounds, "text": fv_text, "feedback": fv_feedback})


def _finalize_delivery(repo: Path, state: dict, final_verify_info: dict, latest_diff: str) -> int:
    latest_diff = latest_diff or _get_repo_diff_summary(repo)
    state["status"] = "DONE"
    state["gate"] = ""
    state["updated_at"] = protocol.utc_now_iso()
    report_md = build_final_report(state, final_verify_info, latest_diff)
    try:
        usage_records = protocol.read_usage_records(repo)
        if usage_records:
            summary = usage_report.summarize_usage(usage_records, state)
            report_md = report_md.rstrip() + "\n\n" + usage_report.format_compact_markdown(summary)
    except Exception:
        pass
    report_file = protocol.write_final_report(repo, report_md)
    state["final_report_path"] = str(report_file)
    protocol.save_state(repo, state)
    _live_status_update(
        repo,
        state,
        task_id="DONE",
        role="commander",
        state_source="orchestrator_inferred",
        human_action="已完成（DONE）",
        detail_target=report_file.name,
        step_elapsed_sec=0,
        event="DONE FINAL_REPORT.md written",
    )
    protocol.append_board(repo, "commander", f"[DONE] FINAL_REPORT.md written to {report_file}")
    print("\n" + report_md, flush=True)
    print(f"[commander] ALL TASKS DONE. Report: {report_file}", flush=True)
    _play_completion_chime()
    return 0


def _run_multiphase_flow(
    repo: Path,
    state: dict,
    team_cfg: dict,
    commander_profile: dict,
    recon: dict,
    args: argparse.Namespace,
    timeout_override: dict,
    max_phases: int,
    *,
    planner_profile: dict | None = None,
) -> int:
    active_planner_profile = planner_profile or commander_profile
    recon_text = format_repo_recon(recon)
    bp_md, _ = protocol.read_blueprint(repo, max_lines=1000)
    bp_md = bp_md or ""

    # Step A: Generate blueprint (+ single BLUEPRINT_REVIEW gate when phase_mode == 'blueprint')
    if not state.get("blueprint_approved"):
        revision_feedback = ""
        bp_attempt = 0
        while True:
            bp_attempt += 1
            print(f"[commander] drafting master blueprint ({_format_profile_log(commander_profile)})...", flush=True)
            _live_status_update(
                repo,
                state,
                phase="BLUEPRINT",
                phase_progress=f"attempt {bp_attempt}",
                task_id="BLUEPRINT",
                role="commander:blueprint",
                model=str(commander_profile.get("model") or ""),
                state_source="orchestrator_inferred",
                human_action="等待模型响应",
                detail_target="",
                step_started_at=protocol.utc_now_iso(),
                step_elapsed_sec=0,
                event=f"blueprint attempt {bp_attempt}",
            )
            bp_res = _run_commander_agent(
                repo,
                _build_blueprint_prompt(
                    state["goal"],
                    max_phases,
                    recon_text=recon_text,
                    revision_feedback=revision_feedback,
                    previous_blueprint=bp_md,
                    aoci_usable=bool(recon.get("aoci_usable")),
                    has_aoci=bool(recon.get("has_aoci")),
                    repo=repo,
                    run_id=f"BLUEPRINT-r{bp_attempt}",
                    timestamp=protocol.utc_now_iso(),
                ),
                role_key="commander:blueprint",
                mode=COMMANDER_MODE,
                model=commander_profile["model"] or None,
                effort=commander_profile["effort"] or None,
                json_schema=BLUEPRINT_JSON_SCHEMA,
                timeout=commander_profile["timeout"],
                idle_timeout=commander_profile["idle_timeout"],
                stream=True,
                on_activity=_make_activity_callback(
                    repo,
                    state,
                    task_id="BLUEPRINT",
                    role="commander:blueprint",
                    model=str(commander_profile.get("model") or ""),
                ),
            )
            exit_code, bp_raw, bp_conv_id, raw_error = bp_res
            _record_usage(
                repo,
                phase="BLUEPRINT",
                task_id="BLUEPRINT",
                run_id=f"BLUEPRINT-r{bp_attempt}",
                role="commander:blueprint",
                round_num=bp_attempt,
                profile=commander_profile,
                status="DONE" if exit_code == 0 else "ERROR",
                usage=getattr(bp_res, "usage", None),
                is_retry=bp_attempt > 1,
                retry_reason="" if exit_code == 0 else ("revise" if revision_feedback else "blueprint_error"),
                conversation_id=bp_conv_id,
            )
            if bp_conv_id:
                state["conversations"]["blueprint"] = bp_conv_id
            if exit_code != 0:
                decision = trigger_need_human(
                    repo,
                    state,
                    f"Blueprint generation failed: exit={exit_code} {raw_error[:200]}",
                    non_interactive=args.non_interactive,
                    poll=args.poll,
                )
                if decision in ("HALT", "ABORT"):
                    return 2
                continue

            bp_md, phases = parse_blueprint_response(bp_raw, max_phases)
            if not phases:
                decision = trigger_need_human(
                    repo,
                    state,
                    "Blueprint planner returned empty or unparseable phases.",
                    non_interactive=args.non_interactive,
                    poll=args.poll,
                )
                if decision in ("HALT", "ABORT"):
                    return 2
                continue

            bp_file = protocol.write_blueprint(repo, bp_md)
            state["blueprint_path"] = str(bp_file)
            state["phases"] = phases
            state["updated_at"] = protocol.utc_now_iso()
            protocol.save_state(repo, state)
            protocol.append_board(
                repo,
                "commander",
                f"[BLUEPRINT] Generated {len(phases)} phase(s): {', '.join(p['id'] for p in phases)}",
            )

            if state.get("phase_mode") == "full_auto":
                state["blueprint_approved"] = True
                state["status"] = "RUNNING"
                state["updated_at"] = protocol.utc_now_iso()
                protocol.save_state(repo, state)
                break

            cmd, extra = trigger_blueprint_gate(
                repo,
                state,
                f"BLUEPRINT.md ready with {len(phases)} phase(s). Review and approve once to run all phases automatically.",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if cmd in ("HALT", "ABORT"):
                return 2
            if cmd == "REVISE":
                revision_feedback = extra or "Please revise the blueprint based on project needs."
                continue

            state["blueprint_approved"] = True
            if extra:
                bp_md = bp_md.rstrip() + f"\n\n## Approved Human Adjustments\n\n{extra}\n"
                protocol.write_blueprint(repo, bp_md)
                _add_human_directive(repo, state, extra, log_board=False)
            state["updated_at"] = protocol.utc_now_iso()
            protocol.save_state(repo, state)
            break

    # Step B: Safe local git branch archive (only on clean git repo with commits)
    if not state.get("archive_checked"):
        run_id = str(state.get("run_id") or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
        state["run_id"] = run_id
        branch, info = protocol.create_safe_work_branch(repo, run_id)
        state["work_branch"] = branch or ""
        state["archive_checked"] = True
        state["archive_note"] = info
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)
        if branch:
            protocol.append_board(repo, "commander", f"[ARCHIVE] Branch ready: {branch} ({info})")
        else:
            protocol.append_board(repo, "commander", f"[ARCHIVE] Skipped git branch: {info}")

    # Step C: Execute phases sequentially with handoff + context reset + local commit
    state["status"] = "RUNNING"
    state["updated_at"] = protocol.utc_now_iso()
    protocol.save_state(repo, state)

    for p_idx, phase in enumerate(state.get("phases", [])):
        if phase.get("status") == "DONE":
            continue
        pid = str(phase["id"])
        state["current_phase_id"] = pid
        state["current_phase_index"] = p_idx
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)
        protocol.append_board(repo, "commander", f"[PHASE_START] {pid}: {phase.get('title', pid)}")

        while not phase.get("tasks"):
            phase_bp = _extract_blueprint_phase_section(bp_md, phase)
            handoff_text = protocol.read_handoff(repo)
            phase_goal = f"Execute phase {pid}: {phase.get('title', pid)} — {phase.get('scope', '')}"
            active_cfg = _reload_team_config(repo, team_cfg)
            web_plan_text, used_web_plan = _maybe_run_web_planning_advisor(
                repo,
                state,
                active_cfg,
                f"{phase_goal}\n\n{phase_bp}",
                recon_text,
                stage=f"{pid}:planning",
            )
            eff_phase_planner = (
                _resolve_light_profile(active_cfg, "code", active_planner_profile, overrides=timeout_override or None)
                if used_web_plan
                else active_planner_profile
            )
            print(f"[commander] planning tasks for {pid} ({_format_profile_log(eff_phase_planner)})...", flush=True)
            exit_code, p_tasks, plan_conv_id, raw_error, _ = _plan_tasks_with_repair(
                repo,
                f"Phase {pid} planner",
                _build_planner_prompt(
                    phase_goal,
                    args.max_tasks,
                    recon_text=recon_text,
                    phase_context=phase_bp,
                    handoff_text=handoff_text,
                    aoci_usable=bool(recon.get("aoci_usable")),
                    has_aoci=bool(recon.get("has_aoci")),
                    repo=repo,
                    run_id=f"{pid}-PLANNER",
                    timestamp=protocol.utc_now_iso(),
                    web_plan_text=web_plan_text,
                ),
                args.max_tasks,
                eff_phase_planner,
                phase=pid,
                task_id=f"{pid}-PLANNER",
            )
            if plan_conv_id:
                state.setdefault("conversations", {})[f"planner_{pid}"] = plan_conv_id
            if exit_code != 0:
                decision = trigger_need_human(
                    repo,
                    state,
                    f"Phase {pid} planner failed: exit={exit_code} {raw_error[:300]}",
                    non_interactive=args.non_interactive,
                    poll=args.poll,
                )
                if decision in ("HALT", "ABORT"):
                    return 2
                continue
            if not p_tasks:
                decision = trigger_need_human(
                    repo,
                    state,
                    f"Phase {pid} planner returned empty or unparseable task list ({raw_error}).",
                    non_interactive=args.non_interactive,
                    poll=args.poll,
                )
                if decision in ("HALT", "ABORT"):
                    return 2
                continue
            for idx, pt in enumerate(p_tasks, start=1):
                if not str(pt["id"]).startswith(f"{pid}-"):
                    pt["id"] = f"{pid}-T{idx}"
            phase["tasks"] = p_tasks

        state["tasks"] = phase["tasks"]
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)
        phase_start_snapshot = worker.capture_workspace_snapshot(repo)

        t_idx = 0
        while t_idx < len(phase["tasks"]):
            task = phase["tasks"][t_idx]
            state["current_task_index"] = t_idx
            if task.get("status") in ("DONE", "SKIPPED"):
                t_idx += 1
                continue
            res, _ = _run_phase_task_round_loop(
                repo,
                state,
                task,
                team_cfg,
                args,
                timeout_override,
                reset_first_round=True,
            )
            if res in ("HALT", "ABORT"):
                return 2
            t_idx += 1

        # Phase close-out review (triggered by enable_phase_review or review_policy milestone/phase_end) + HANDOFF.md
        diff_after_phase = _get_repo_diff_summary(repo)
        active_cfg = _reload_team_config(repo, team_cfg)
        phase_review_policy = resolve_review_policy(active_cfg, str(state.get("phase_mode") or "blueprint"))
        should_run_phase_review = bool(active_cfg.get("enable_phase_review", False)) or phase_review_policy in (
            "milestone",
            "phase_end",
        )
        if should_run_phase_review:
            max_pr_rounds = max(1, int(args.max_rounds))
            summary_block = "Phase completed."
            for pr_round in range(1, max_pr_rounds + 1):
                active_cfg = _reload_team_config(repo, team_cfg)
                inline_max = resolve_inline_diff_max_bytes(active_cfg)
                diff_after_phase = _get_repo_diff_summary(repo)
                p_files, p_snap_diff = worker.compute_snapshot_diff(
                    phase_start_snapshot, worker.capture_workspace_snapshot(repo)
                )
                p_diff_file = ""
                if p_snap_diff:
                    saved_p = worker.write_snapshot_diff_file(repo, f"{pid}-phase-r{pr_round}", p_snap_diff)
                    try:
                        p_diff_file = saved_p.resolve().relative_to(repo).as_posix()
                    except ValueError:
                        p_diff_file = str(saved_p)
                p_git_diff = protocol.get_scoped_git_diff(repo, None, max_bytes=inline_max + 4096, max_lines=600)
                p_diff_ctx = worker.build_review_diff_context(
                    repo,
                    git_diff=p_git_diff,
                    diff_file=p_diff_file,
                    files_changed=p_files,
                    inline_diff_max_bytes=inline_max,
                    fallback_diff_name=f"{pid}-phase-r{pr_round}",
                )
                if (not diff_after_phase or diff_after_phase.strip() == "(no git changes)") and p_diff_ctx["files_changed"]:
                    diff_after_phase = "\n".join(f"M {p}" for p in p_diff_ctx["files_changed"])
                pr_profile = protocol.resolve_task_profile(
                    active_cfg,
                    "review",
                    tier=phase.get("tier") or "standard",
                    round_num=pr_round,
                    overrides=timeout_override or None,
                    quality_revise_count=max(0, pr_round - 1),
                )
                pr_session_mode = protocol.session_settings(active_cfg)["session_mode"]
                pr_profile["session_mode"] = pr_session_mode
                pr_run_id = f"{pid}-REVIEW-r{pr_round}-review"
                pr_prompt_parts = [
                    f"You are the read-only Reviewer closing out phase {pid}: {phase.get('title', pid)} (round {pr_round}).",
                    f"Verification target: {phase.get('verification', '')}",
                    DIFF_FIRST_REVIEW_POLICY,
                    REVIEW_ANTI_BLOAT_VETO_POLICY,
                    CONCISE_SYNC_TEST_POLICY,
                    f"Git diff summary:\n{diff_after_phase}",
                ]
                phase_hygiene = worker.run_hygiene_gate(repo, active_cfg, run_id=f"{pid}-phase-r{pr_round}")
                phase_hygiene_block = _format_hygiene_result_block(phase_hygiene)
                if phase_hygiene_block:
                    pr_prompt_parts.append(phase_hygiene_block)
                if p_diff_ctx["prompt_block"]:
                    pr_prompt_parts.append(p_diff_ctx["prompt_block"])
                pr_prompt_parts.append(
                    "Return `VERDICT: APPROVE` (or `REVISE`/`NEED_HUMAN`) plus a concise handoff summary "
                    "covering modified files, exported interfaces, key decisions, and test results."
                )
                pr_prompt = "\n\n".join(pr_prompt_parts)
                protocol.write_task(
                    repo,
                    "review",
                    {
                        "task_id": f"{pid}-REVIEW",
                        "run_id": pr_run_id,
                        "role": "review",
                        "round": pr_round,
                        "prompt": pr_prompt,
                        "resume_conversation_id": None,
                        "reset_context": True,
                        "execution_profile": pr_profile,
                        "session_mode": pr_session_mode,
                        "force_new_session": True,
                        "timeout": pr_profile["timeout"],
                        "idle_timeout": pr_profile["idle_timeout"],
                        "created_at": protocol.utc_now_iso(),
                    },
                )
                pr_wait_timeout = (pr_profile["timeout"] + 60) if pr_profile["timeout"] > 0 else 0
                pr_report, pr_wait_err = _wait_for_report(
                    repo,
                    "review",
                    pr_run_id,
                    args.poll,
                    pr_wait_timeout,
                    task_id=f"{pid}-REVIEW",
                    check_interval_sec=_resolve_check_interval(team_cfg, args),
                )
                if pr_report is None and pr_wait_err and "exited unexpectedly" in pr_wait_err:
                    decision = trigger_need_human(
                        repo,
                        state,
                        pr_wait_err,
                        non_interactive=args.non_interactive,
                        poll=args.poll,
                    )
                    if decision in ("HALT", "ABORT"):
                        return 2
                if pr_report is not None:
                    pr_ok = pr_report.get("status") == "DONE" and pr_report.get("exit_code", 1) == 0
                    _record_usage(
                        repo,
                        phase=pid,
                        task_id=f"{pid}-REVIEW",
                        run_id=pr_run_id,
                        role="phase_review",
                        round_num=pr_round,
                        profile=pr_report.get("execution_profile") or pr_profile,
                        status=str(pr_report.get("status") or ("DONE" if pr_ok else "ERROR")),
                        usage=pr_report.get("usage"),
                        is_retry=pr_round > 1,
                        retry_reason="" if pr_ok else (_classify_infra_retry(pr_report) or "phase_review_error"),
                        conversation_id=pr_report.get("conversation_id"),
                    )
                pr_text = str(pr_report.get("text") or "Phase completed.") if pr_report else (pr_wait_err or "Phase close-out review timed out.")
                summary_block = pr_text.strip()[:1200]
                pr_verdict, pr_feedback = parse_review_verdict(pr_text)
                if pr_verdict == "REVISE" and pr_round < max_pr_rounds:
                    rework_tid = f"{pid}-REWORK-{pr_round}"
                    rework_task = {
                        "id": rework_tid,
                        "title": f"Phase {pid} review remediation (r{pr_round})",
                        "instructions": f"Fix issues identified during phase {pid} close-out review:\n{pr_feedback}",
                        "acceptance": f"All phase {pid} close-out review findings resolved and tests pass.",
                        "status": "PENDING",
                        "rounds_used": 0,
                        "tier": "heavy",
                        "source": "phase_review_rework",
                    }
                    phase["tasks"].append(rework_task)
                    state["tasks"] = phase["tasks"]
                    state["updated_at"] = protocol.utc_now_iso()
                    protocol.save_state(repo, state)
                    protocol.append_board(
                        repo,
                        "commander",
                        f"[PHASE_REVIEW:REVISE] {pid} r{pr_round} dispatched remediation {rework_tid}",
                    )
                    rw_res, _ = _run_phase_task_round_loop(
                        repo,
                        state,
                        rework_task,
                        team_cfg,
                        args,
                        timeout_override,
                        reset_first_round=True,
                    )
                    if rw_res in ("HALT", "ABORT"):
                        return 2
                    continue
                break
        else:
            task_bullets: list[str] = []
            for t in phase["tasks"]:
                t_sum = str(t.get("last_summary") or "").strip()
                suffix = f" — {t_sum}" if t_sum else ""
                task_bullets.append(
                    f"  - `{t.get('id', '?')}` [{t.get('status', 'DONE')}, r{t.get('rounds_used', 1)}]: "
                    f"{t.get('title', '')}{suffix}"
                )
            summary_block = (
                "Auto-generated from approved task reports (`enable_phase_review=false`):\n"
                + ("\n".join(task_bullets) if task_bullets else "  - (no tasks)")
            )
            protocol.append_board(
                repo,
                "commander",
                f"[PHASE_HANDOFF] {pid} generated by script (enable_phase_review=false)",
            )

        handoff_section = (
            f"## {pid}: {phase.get('title', pid)}\n"
            f"- Completed at: `{protocol.utc_now_iso()}`\n"
            f"- Tasks: {', '.join(t.get('id', '?') for t in phase['tasks'])}\n"
            f"- Diff:\n```text\n{diff_after_phase}\n```\n"
            f"- Summary:\n{summary_block}"
        )
        protocol.append_handoff(repo, handoff_section)

        # Reset all role conversation IDs between phases for clean context
        state["conversations"] = {}
        phase["status"] = "DONE"
        if state.get("work_branch"):
            committed, commit_info = protocol.safe_local_phase_commit(
                repo,
                pid,
                str(phase.get("title") or pid),
                str(state["work_branch"]),
            )
            if committed:
                phase["commit"] = commit_info
                protocol.append_board(repo, "commander", f"[ARCHIVE] {pid} local commit: {commit_info}")
            else:
                protocol.append_board(repo, "commander", f"[ARCHIVE] {pid} commit skipped: {commit_info}")
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)
        protocol.append_board(repo, "commander", f"[PHASE_DONE] {pid} completed (conversations reset)")

    # Step D: Ensure uncovered human directives are executed before FINAL_VERIFY
    uncovered = _get_uncovered_directives(state)
    if uncovered:
        ftask = {
            "id": "FOLLOWUP-T1",
            "title": "Follow-up human directives",
            "instructions": "\n".join(f"- {d['text']}" for d in uncovered),
            "acceptance": "All pending human directives implemented and verified.",
            "tier": "standard",
            "status": "PENDING",
            "rounds_used": 0,
            "source": "human_followup",
        }
        state["tasks"].append(ftask)
        res, _ = _run_phase_task_round_loop(repo, state, ftask, team_cfg, args, timeout_override, reset_first_round=True)
        if res in ("HALT", "ABORT"):
            return 2

    # Step E: Final verify & FINAL_REPORT.md
    rc, latest_diff, fv_info = _execute_final_verify_and_report(
        repo,
        state,
        team_cfg,
        args,
        timeout_override,
        final_verify_rounds=1,
    )
    if rc == 2:
        return 2
    if rc == -1:
        fv_info = {
            "verdict": "REVISE",
            "rounds": 1,
            "text": fv_info.get("text", ""),
            "warning": f"FINAL_VERIFY noted follow-up items: {str(fv_info.get('feedback', ''))[:160]}",
        }
    return _finalize_delivery(repo, state, fv_info, latest_diff)


def run_commander(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    protocol.ensure_team_layout(repo)

    cmd_overrides: dict = {}
    if getattr(args, "model", None):
        cmd_overrides["model"] = args.model
    if getattr(args, "effort", None):
        cmd_overrides["effort"] = args.effort
    timeout_override: dict = {}
    if getattr(args, "task_timeout", None) is not None:
        timeout_override["timeout"] = int(args.task_timeout)
        cmd_overrides["timeout"] = int(args.task_timeout)

    team_cfg = protocol.load_team_config(
        repo,
        preset=getattr(args, "preset", None),
        overrides={"commander": cmd_overrides} if cmd_overrides else None,
    )
    cfg_errors = protocol.validate_team_config(team_cfg)
    if cfg_errors:
        err_joined = "; ".join(cfg_errors)
        print(f"[commander] invalid team config: {err_joined}", flush=True)
        protocol.append_board(repo, "commander", f"[CONFIG_ERROR] {err_joined}")
        return 2
    commander_profile = protocol.resolve_task_profile(team_cfg, "commander")
    planner_profile = protocol.resolve_task_profile(team_cfg, "planner")
    active_session_mode = protocol.session_settings(team_cfg)["session_mode"]
    commander_profile["session_mode"] = active_session_mode
    planner_profile["session_mode"] = active_session_mode
    max_phases = int(getattr(args, "max_phases", None) or team_cfg.get("max_phases") or 6)
    cfg_phase_mode = str(team_cfg.get("default_phase_mode") or "blueprint").strip().lower()
    req_phase_mode = getattr(args, "phase_mode", None)
    resume_run = bool(getattr(args, "resume_run", False))

    existing_state = protocol.load_state(repo) if resume_run else {}
    if resume_run and existing_state:
        state = existing_state
        state["status"] = "RUNNING"
        state["gate"] = ""
        state["need_human_reason"] = ""
        state.setdefault("active_human_directives", [])
        state.setdefault("conversations", {})
        state.setdefault("phases", [])
        if getattr(args, "goal", None):
            state["goal"] = args.goal
        phase_mode = str(req_phase_mode or state.get("phase_mode") or cfg_phase_mode)
        state["phase_mode"] = phase_mode
        state["preset"] = team_cfg["active_preset"]
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)
        stale_note = protocol.consume_inbox_human(repo)
        if stale_note:
            stale_cmd, stale_extra = parse_human_control_command(stale_note, allow_revise=True)
            if stale_cmd == "ABORT":
                protocol.append_board(
                    repo,
                    "commander",
                    f"[RESUME_RUN] Cleared stale ABORT from inbox_human.md ({len(stale_note)} chars).",
                )
            elif stale_cmd in ("APPROVE", "RESUME", "SKIP"):
                if stale_extra:
                    _add_human_directive(repo, state, stale_extra)
            else:
                _add_human_directive(repo, state, stale_note)
        protocol.append_board(repo, "commander", f"[RESUME_RUN] Resuming run (phase_mode={phase_mode})")
    else:
        goal_val = str(getattr(args, "goal", "") or "").strip()
        if not goal_val:
            print("[commander] error: --goal or --goal-file is required for a new run.", flush=True)
            return 2
        phase_mode = str(req_phase_mode or cfg_phase_mode)
        if phase_mode not in protocol.VALID_PHASE_MODES:
            phase_mode = "blueprint"
        state = {
            "run_id": datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"),
            "goal": goal_val,
            "preset": team_cfg["active_preset"],
            "phase_mode": phase_mode,
            "gate": "",
            "blueprint_approved": False,
            "blueprint_path": "",
            "work_branch": "",
            "archive_checked": False,
            "archive_note": "",
            "current_phase_id": "",
            "current_phase_index": 0,
            "phases": [],
            "status": "PLANNING",
            "max_rounds": args.max_rounds,
            "max_tasks": args.max_tasks,
            "current_task_index": 0,
            "tasks": [],
            "human_notes": [],
            "active_human_directives": [],
            "conversations": {},
            "need_human_reason": "",
            "started_at": protocol.utc_now_iso(),
            "updated_at": protocol.utc_now_iso(),
            "commander_pid": os.getpid(),
        }
        protocol.save_state(repo, state)
        stale_inbox = protocol.consume_inbox_human(repo)
        if stale_inbox:
            protocol.append_board(
                repo,
                "commander",
                f"[CLEANUP] Cleared stale inbox_human.md from previous session ({len(stale_inbox)} chars).",
            )
        protocol.append_board(
            repo,
            "commander",
            f"Goal registered (preset={team_cfg['active_preset']}, phase_mode={phase_mode}, "
            f"{_format_profile_log(commander_profile)}): {state['goal']}",
        )

    goal_hits = detect_high_risk_matches(str(state.get("goal") or ""))
    if goal_hits and not resume_run:
        decision = trigger_need_human(
            repo,
            state,
            format_high_risk_reason("goal", goal_hits),
            non_interactive=args.non_interactive,
            poll=args.poll,
        )
        if decision in ("HALT", "ABORT"):
            return 2

    recon = collect_repo_recon(repo)
    state["recon"] = {
        "entry_count": len(recon["entries"]),
        "truncated": recon["truncated"],
        "config_files": recon["config_files"],
        "has_agents_md": recon["has_agents_md"],
        "has_aoci": recon["has_aoci"],
        "aoci_usable": recon["aoci_usable"],
        "git_dirty_lines": recon["git_dirty_lines"],
    }
    state["updated_at"] = protocol.utc_now_iso()
    protocol.save_state(repo, state)
    recon_summary = (
        f"[RECON] entries={len(recon['entries'])}{'+' if recon['truncated'] else ''} "
        f"configs={','.join(recon['config_files']) or 'none'} "
        f"agents_md={recon['has_agents_md']} aoci={recon['has_aoci']} aoci_usable={recon['aoci_usable']} "
        f"git_dirty={recon['git_dirty_lines']}"
    )
    protocol.append_board(repo, "commander", recon_summary)
    print(f"[commander] {recon_summary}", flush=True)

    if state["phase_mode"] in ("blueprint", "full_auto"):
        return _run_multiphase_flow(
            repo,
            state,
            team_cfg,
            commander_profile,
            recon,
            args,
            timeout_override,
            max_phases,
            planner_profile=planner_profile,
        )
    budget_blocked, budget_reason = _check_budget_guard(repo, team_cfg, state, args)
    if budget_blocked:
        return 2

    single_max_tasks = resolve_single_max_tasks(team_cfg)
    plan_max_tasks = min(int(args.max_tasks), single_max_tasks) if int(args.max_tasks) > 0 else single_max_tasks
    recon_text_single = format_repo_recon(recon)
    while not state.get("tasks"):
        active_cfg = _reload_team_config(repo, team_cfg)
        web_plan_text, used_web_plan = _maybe_run_web_planning_advisor(
            repo,
            state,
            active_cfg,
            state["goal"],
            recon_text_single,
            stage="SINGLE:planning",
        )
        eff_single_planner = (
            _resolve_light_profile(active_cfg, "code", planner_profile, overrides=timeout_override or None)
            if used_web_plan
            else planner_profile
        )
        print(
            f"[commander] planning tasks (mode={COMMANDER_MODE}, preset={team_cfg['active_preset']}, "
            f"single_max_tasks={plan_max_tasks}, {_format_profile_log(eff_single_planner)})...",
            flush=True,
        )
        exit_code, tasks, plan_conv_id, raw_error, _ = _plan_tasks_with_repair(
            repo,
            "Planner",
            _build_planner_prompt(
                state["goal"],
                plan_max_tasks,
                recon_text_single,
                aoci_usable=bool(recon.get("aoci_usable")),
                has_aoci=bool(recon.get("has_aoci")),
                repo=repo,
                run_id="PLANNER",
                timestamp=protocol.utc_now_iso(),
                phase_mode="single",
                web_plan_text=web_plan_text,
            ),
            plan_max_tasks,
            eff_single_planner,
            phase="SINGLE",
            task_id="PLANNER",
        )
        if plan_conv_id:
            state["conversations"]["planner"] = plan_conv_id
        if exit_code != 0:
            decision = trigger_need_human(
                repo,
                state,
                f"Planner failed: exit={exit_code} {raw_error[:300]}",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT"):
                return 2
            continue

        if not tasks:
            decision = trigger_need_human(
                repo,
                state,
                f"Planner returned empty or unparseable task list ({raw_error}).",
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if decision in ("HALT", "ABORT"):
                return 2
            continue

        state["tasks"] = tasks
        state["status"] = "RUNNING"
        state["updated_at"] = protocol.utc_now_iso()
        protocol.save_state(repo, state)
        protocol.append_board(
            repo,
            "commander",
            f"Planned {len(tasks)} task(s): {', '.join(t['id'] for t in tasks)}",
        )

    task_idx = 0
    final_verify_rounds = 0
    final_verify_info: dict = {}
    latest_diff = ""
    single_start_snapshot = worker.capture_workspace_snapshot(repo)

    while task_idx < len(state["tasks"]):
        task = state["tasks"][task_idx]
        state["current_task_index"] = task_idx
        if task.get("status") not in ("DONE", "SKIPPED"):
            res, _ = _run_phase_task_round_loop(
                repo,
                state,
                task,
                team_cfg,
                args,
                timeout_override,
                reset_first_round=False,
            )
            if res in ("HALT", "ABORT"):
                return 2

        if task_idx + 1 == len(state["tasks"]):
            inbox_res = poll_inbox_human(
                repo,
                state,
                non_interactive=args.non_interactive,
                poll=args.poll,
            )
            if inbox_res in ("HALT", "ABORT"):
                return 2
            uncovered = _get_uncovered_directives(state)
            if uncovered:
                if len(state["tasks"]) < args.max_tasks:
                    fid = f"T{len(state['tasks']) + 1}"
                    joined_dirs = "\n".join(f"- {d['text']}" for d in uncovered)
                    followup_task = {
                        "id": fid,
                        "title": "Follow-up human directives",
                        "instructions": f"Implement the pending human directive(s):\n{joined_dirs}",
                        "acceptance": "All listed human directives are implemented and verified by tests.",
                        "status": "PENDING",
                        "rounds_used": 0,
                        "tier": "standard",
                        "source": "human_followup",
                    }
                    state["tasks"].append(followup_task)
                    state["updated_at"] = protocol.utc_now_iso()
                    protocol.save_state(repo, state)
                    summary = "; ".join(str(d["text"])[:60] for d in uncovered)
                    protocol.append_board(
                        repo,
                        "commander",
                        f"[FOLLOWUP] Appended {fid} for uncovered human directive(s): {summary}",
                    )
                    print(f"[commander] appended follow-up task {fid} for uncovered directives", flush=True)
                else:
                    decision = trigger_need_human(
                        repo,
                        state,
                        f"Uncovered human directive(s) remain but max_tasks ({args.max_tasks}) reached.",
                        non_interactive=args.non_interactive,
                        poll=args.poll,
                    )
                    if decision in ("HALT", "ABORT"):
                        return 2
                    if decision == "SKIP":
                        break

        if task_idx + 1 == len(state["tasks"]):
            final_verify_rounds += 1
            rc, latest_diff, fv_info = _execute_final_verify_and_report(
                repo,
                state,
                team_cfg,
                args,
                timeout_override,
                final_verify_rounds=final_verify_rounds,
                latest_diff=latest_diff,
                phase_start_snapshot=single_start_snapshot,
            )
            if rc == 2:
                return 2
            if rc == 0:
                final_verify_info = fv_info
                break

            fv_feedback = str(fv_info.get("feedback") or "")
            if final_verify_rounds >= args.max_rounds or len(state["tasks"]) >= args.max_tasks:
                decision = trigger_need_human(
                    repo,
                    state,
                    f"FINAL_VERIFY rejected (round {final_verify_rounds}/{args.max_rounds}): {fv_feedback[:160]}",
                    non_interactive=args.non_interactive,
                    poll=args.poll,
                )
                if decision in ("HALT", "ABORT"):
                    return 2
                final_verify_info = {
                    "verdict": "SKIPPED",
                    "rounds": final_verify_rounds,
                    "text": fv_info.get("text", ""),
                    "warning": "FINAL_VERIFY gaps waived by human.",
                }
                break

            rid = f"T{len(state['tasks']) + 1}"
            rework_task = {
                "id": rid,
                "title": "FINAL_VERIFY remediation",
                "instructions": f"Fix issues identified during FINAL_VERIFY round {final_verify_rounds}:\n{fv_feedback}",
                "acceptance": "All FINAL_VERIFY findings resolved and tests pass.",
                "status": "PENDING",
                "rounds_used": 0,
                "tier": "heavy",
                "source": "final_verify_rework",
            }
            state["tasks"].append(rework_task)
            state["updated_at"] = protocol.utc_now_iso()
            protocol.save_state(repo, state)
            protocol.append_board(repo, "commander", f"[FINAL_VERIFY] Appended remediation task {rid}")
            print(f"[commander] appended remediation task {rid} from FINAL_VERIFY", flush=True)

        task_idx += 1

    return _finalize_delivery(repo, state, final_verify_info, latest_diff)


def main() -> int:
    parser = argparse.ArgumentParser(description="Plan-mode Commander orchestrator for D:\\agy-team.")
    parser.add_argument("--repo", required=True, help="Target git repository path.")
    goal_group = parser.add_mutually_exclusive_group(required=False)
    goal_group.add_argument("--goal", default=None, help="High-level goal to plan and execute.")
    goal_group.add_argument(
        "--goal-file",
        default=None,
        help="Path to a UTF-8 text file containing the high-level goal.",
    )
    parser.add_argument("--max-rounds", type=int, default=3, help="Max code/review rounds per task.")
    parser.add_argument("--max-tasks", type=int, default=8, help="Max tasks allowed in the plan.")
    parser.add_argument(
        "--max-phases",
        type=int,
        default=None,
        help="Max phases in blueprint/full_auto mode (defaults to config.json).",
    )
    parser.add_argument(
        "--phase-mode",
        default=None,
        choices=protocol.VALID_PHASE_MODES,
        help="Phase mode: blueprint, single, or full_auto (defaults to config.json).",
    )
    parser.add_argument(
        "--resume-run",
        action="store_true",
        help="Resume an interrupted run from existing state.json / BLUEPRINT.md / HANDOFF.md.",
    )
    parser.add_argument(
        "--preset",
        default="auto",
        choices=protocol.VALID_PRESETS,
        help="Model tier routing preset (default: auto).",
    )
    parser.add_argument("--model", default=None, help="Optional model override for planner.")
    parser.add_argument("--effort", default=None, help="Optional reasoning effort override for planner.")
    parser.add_argument("--poll", type=float, default=1.0, help="Polling interval in seconds.")
    parser.add_argument(
        "--check-interval",
        type=float,
        default=None,
        help="Periodic worker progress check interval in seconds (defaults to config check_interval_sec).",
    )
    parser.add_argument(
        "--task-timeout",
        type=int,
        default=None,
        help="Optional timeout override per agy turn in seconds (0 = unlimited; defaults to config tier timeout).",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Exit with code 2 on NEED_HUMAN instead of waiting for inbox_human.md.",
    )
    args = parser.parse_args()
    if args.goal_file:
        goal_path = Path(args.goal_file)
        if not goal_path.is_file():
            print(f"[commander] error: goal file not found: {goal_path}", flush=True)
            return 2
        goal_text = goal_path.read_text(encoding="utf-8-sig").strip()
        if not goal_text:
            print(f"[commander] error: goal file is empty: {goal_path}", flush=True)
            return 2
        args.goal = goal_text
    elif args.goal is not None:
        goal_text = str(args.goal).strip()
        if not goal_text:
            print("[commander] error: --goal must not be empty.", flush=True)
            return 2
        args.goal = goal_text
    elif args.resume_run:
        fallback_goal = protocol.goal_path(args.repo)
        if fallback_goal.is_file():
            args.goal = fallback_goal.read_text(encoding="utf-8-sig").strip() or None
        else:
            args.goal = None
    else:
        print("[commander] error: one of --goal, --goal-file, or --resume-run is required.", flush=True)
        return 2
    try:
        return run_commander(args)
    except KeyboardInterrupt:
        print("\n[commander] interrupted.", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
