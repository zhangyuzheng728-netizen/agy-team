"""Pure-stdlib Gemini Web Advisor client for D:\\agy-team.

Calls gemini_web_bridge/cli.py via subprocess, supports bounded multi-round
self-critique and session continuation, logs every call to
.agent_team/web_advisor.jsonl, and degrades gracefully on any bridge/browser
unavailability without blocking the CLI workflow.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from typing import Any
from urllib.parse import urlsplit
import contextlib

DEFAULT_STAGE_TIMEOUTS_SEC: dict[str, int] = {
    "plan": 240,
    "pre_review": 240,
    "ask_web": 150,
    "pre_escalation": 150,
}

DEFAULT_MODEL_PRIORITY: list[str] = [
    "Pro",
    "Thinking",
    "Deep Think",
    "Advanced",
    "Ultra",
    "Neon",
]

SOFT_ERROR_MAX_LEN = 220
_SOFT_ERROR_PHRASES: tuple[str, ...] = (
    "i'm having a hard time fulfilling your request",
    "i am having a hard time fulfilling your request",
    "i encountered an error doing what you asked",
    "i seem to be encountering an error",
    "something went wrong",
    "i can't help with that",
    "i cannot help with that",
    "i can't assist with that",
    "i cannot assist with that",
    "i'm unable to fulfill your request",
    "i am unable to fulfill your request",
    "i cannot fulfill this request",
    "i'm unable to help with that",
    "i'm not able to help with that",
    "there was an error generating a response",
    "unable to process your request",
    "as a language model, i can't",
    "as an ai language model",
    "我只是一个语言模型",
    "理解不了这个问题",
    "抱歉，我无法完成这个请求",
    "抱歉，我无法满足你的请求",
    "抱歉，我无法回答这个问题",
    "我无法协助处理此请求",
    "暂时无法处理您的请求",
)

_DEFAULT_BRIDGE_DIR = Path(__file__).resolve().parent.parent / "gemini_web_bridge"

DEFAULT_WEB_ADVISOR_CONFIG: dict[str, Any] = {
    "enabled": True,
    "python_exe": str(_DEFAULT_BRIDGE_DIR / ".venv" / "Scripts" / "python.exe"),
    "cli_path": str(_DEFAULT_BRIDGE_DIR / "cli.py"),
    "cdp_url": "http://127.0.0.1:9222",
    "cdp_fast_probe": False,
    "cdp_probe_timeout_sec": 1.0,
    "connect_retries": 2,
    "connect_backoff_sec": 0.3,
    "timeout_sec": 240,
    "stage_timeouts_sec": dict(DEFAULT_STAGE_TIMEOUTS_SEC),
    "model_preference": "pro",
    "model_priority": list(DEFAULT_MODEL_PRIORITY),
    "max_discussion_rounds": 3,
    "web_self_critique_planning": True,
    "prefer_web_before_cli_escalation": True,
    "web_pre_review": True,
    "fallback_on_unavailable": "continue_cli_only",
}

_ASK_WEB_RE = re.compile(r"\[ASK_WEB\]([\s\S]*?)\[/ASK_WEB\]", re.IGNORECASE)

ASK_WEB_PROTOCOL_NOTE = (
    "WEB ADVISOR PROTOCOL (optional): Only if you hit a genuine architectural ambiguity or "
    "complex root-cause question, wrap a concise question in `[ASK_WEB]...[/ASK_WEB]` and stop "
    "without guessing. For routine coding, implement directly without using `[ASK_WEB]`."
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _format_error_excerpt(
    text: str,
    *,
    head_chars: int = 220,
    tail_lines: int = 8,
    max_total_chars: int = 1200,
    max_tail_line_chars: int = 300,
) -> str:
    """Keep a concise head summary plus the last N lines so tracebacks are never lost."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    if len(cleaned) <= max_total_chars and len(lines) <= tail_lines + 3:
        return cleaned
    tail_slice = lines[-tail_lines:] if tail_lines > 0 else []
    tail_text = "\n".join(line[:max_tail_line_chars] for line in tail_slice)
    head_pool = "\n".join(lines[:-tail_lines]) if tail_lines > 0 and len(lines) > tail_lines else ""
    head_text = head_pool[:head_chars].rstrip()
    if head_text and tail_text:
        return f"{head_text}\n...\n{tail_text}"
    if tail_text:
        return tail_text
    return cleaned[:head_chars]


def _utf8_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def detect_soft_error(text: str) -> str | None:
    """Return matched soft-error/refusal phrase if text is a short Gemini refusal/error."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > SOFT_ERROR_MAX_LEN:
        return None
    normalized = stripped.replace("\u2018", "'").replace("\u2019", "'")
    lowered = " ".join(normalized.lower().split())
    for phrase in _SOFT_ERROR_PHRASES:
        if phrase in lowered:
            return phrase
    return None


def probe_cdp_port(
    cdp_url: str = "http://127.0.0.1:9222",
    *,
    timeout_sec: float = 1.0,
    retries: int = 1,
    backoff_sec: float = 0.2,
) -> tuple[bool, str]:
    """Fast read-only TCP probe against the local Chrome CDP port."""
    try:
        parsed = urlsplit(str(cdp_url or "http://127.0.0.1:9222").strip())
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 9222
    except ValueError as exc:
        return (False, f"invalid cdp_url: {exc}")
    if host.lower() not in ("127.0.0.1", "localhost"):
        return (False, f"non-local cdp host blocked: {host}")

    max_attempts = max(1, int(retries) + 1)
    last_err = ""
    for attempt in range(max_attempts):
        sock = None
        try:
            sock = socket.create_connection((host, port), timeout=max(0.05, float(timeout_sec)))
            return (True, "")
        except OSError as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, ConnectionRefusedError) and attempt >= 1:
                break
            if attempt + 1 < max_attempts and backoff_sec > 0:
                time.sleep(min(2.0, float(backoff_sec) * (2 ** attempt)))
        finally:
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()
    return (False, last_err or f"CDP port unreachable at {host}:{port}")


def resolve_web_advisor_config(team_cfg: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_WEB_ADVISOR_CONFIG)
    stage_timeouts = dict(DEFAULT_STAGE_TIMEOUTS_SEC)
    if isinstance(team_cfg, dict):
        raw = team_cfg.get("web_advisor")
        if isinstance(raw, dict):
            for key, val in raw.items():
                if key == "stage_timeouts_sec" and isinstance(val, dict):
                    for sk, sv in val.items():
                        if sv is not None:
                            with contextlib.suppress(TypeError, ValueError):
                                stage_timeouts[str(sk).strip().lower()] = max(10, int(sv))
                elif val is not None:
                    merged[key] = val
    merged["stage_timeouts_sec"] = stage_timeouts
    disable_env = os.environ.get("AGY_TEAM_DISABLE_WEB_ADVISOR", "").strip().lower()
    if disable_env in ("1", "true", "yes"):
        merged["enabled"] = False
    else:
        merged["enabled"] = bool(merged.get("enabled", True))
    try:
        timeout_val = int(merged.get("timeout_sec", 240))
    except (TypeError, ValueError):
        timeout_val = 240
    merged["timeout_sec"] = max(10, timeout_val)
    raw_prio = merged.get("model_priority")
    if isinstance(raw_prio, (list, tuple)):
        prio = [str(item).strip() for item in raw_prio if isinstance(item, str) and item.strip()]
    elif isinstance(raw_prio, str) and raw_prio.strip():
        prio = [item.strip() for item in raw_prio.split(",") if item.strip()]
    else:
        prio = list(DEFAULT_MODEL_PRIORITY)
    merged["model_priority"] = prio or list(DEFAULT_MODEL_PRIORITY)
    try:
        max_rounds = int(merged.get("max_discussion_rounds", 3))
    except (TypeError, ValueError):
        max_rounds = 3
    merged["max_discussion_rounds"] = max(0, max_rounds)
    pref = str(merged.get("model_preference") or "pro").strip().lower()
    merged["model_preference"] = pref if pref in ("pro", "thinking", "auto") else "pro"
    merged["web_self_critique_planning"] = bool(merged.get("web_self_critique_planning", True))
    merged["prefer_web_before_cli_escalation"] = bool(
        merged.get("prefer_web_before_cli_escalation", True)
    )
    merged["web_pre_review"] = bool(merged.get("web_pre_review", True))
    merged["cdp_url"] = str(merged.get("cdp_url") or "http://127.0.0.1:9222").strip()
    merged["cdp_fast_probe"] = bool(merged.get("cdp_fast_probe", False))
    try:
        merged["cdp_probe_timeout_sec"] = max(0.05, float(merged.get("cdp_probe_timeout_sec", 1.0)))
    except (TypeError, ValueError):
        merged["cdp_probe_timeout_sec"] = 1.0
    try:
        merged["connect_retries"] = max(0, int(merged.get("connect_retries", 2)))
    except (TypeError, ValueError):
        merged["connect_retries"] = 2
    try:
        merged["connect_backoff_sec"] = max(0.0, float(merged.get("connect_backoff_sec", 0.3)))
    except (TypeError, ValueError):
        merged["connect_backoff_sec"] = 0.3
    merged["fallback_on_unavailable"] = str(
        merged.get("fallback_on_unavailable") or "continue_cli_only"
    )
    return merged


def resolve_stage_timeout(
    cfg: dict[str, Any] | None,
    stage: str = "",
    explicit_timeout_sec: int | None = None,
) -> int:
    """Resolve effective hard timeout in seconds for a web_advisor call stage."""
    if explicit_timeout_sec is not None and not isinstance(explicit_timeout_sec, bool):
        try:
            val = int(explicit_timeout_sec)
            if val > 0:
                return max(10, val)
        except (TypeError, ValueError):
            pass
    resolved = resolve_web_advisor_config(
        {"web_advisor": cfg} if cfg and "web_advisor" not in cfg else cfg
    )
    stage_map = resolved.get("stage_timeouts_sec") or DEFAULT_STAGE_TIMEOUTS_SEC
    s = str(stage or "").strip().lower()
    if s in stage_map:
        return int(stage_map[s])
    if "plan" in s:
        return int(stage_map.get("plan", resolved["timeout_sec"]))
    if "pre_review" in s or "final_verify" in s or "review" in s:
        return int(stage_map.get("pre_review", resolved["timeout_sec"]))
    if "ask_web" in s:
        return int(stage_map.get("ask_web", resolved["timeout_sec"]))
    if any(tok in s for tok in ("pre_escalation", "rework", "code_error", "revise", "escalat")):
        return int(stage_map.get("pre_escalation", resolved["timeout_sec"]))
    return int(resolved["timeout_sec"])


def extract_ask_web_questions(text: str) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    out: list[str] = []
    for match in _ASK_WEB_RE.finditer(text):
        cleaned = match.group(1).strip()
        if cleaned:
            out.append(cleaned)
    return out


def advisor_log_path(repo: Path) -> Path:
    return Path(repo) / ".agent_team" / "web_advisor.jsonl"


def append_advisor_log(repo: Path | None, entry: dict[str, Any]) -> None:
    if repo is None:
        return
    try:
        target = advisor_log_path(repo)
        target.parent.mkdir(parents=True, exist_ok=True)
        record = {"timestamp": _utc_now_iso(), **entry}
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _parse_json_stdout(stdout: str) -> dict[str, Any] | None:
    raw = (stdout or "").strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    for line in reversed(raw.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def check_health(
    cfg: dict[str, Any] | None = None,
    *,
    repo: Path | None = None,
) -> dict[str, Any]:
    """Run a non-blocking read-only health check against gemini_web_bridge."""
    resolved = resolve_web_advisor_config({"web_advisor": cfg} if cfg and "web_advisor" not in cfg else cfg)
    if not resolved["enabled"]:
        return {
            "available": False,
            "status": "DISABLED",
            "page_url": "",
            "error": "web_advisor is disabled in config",
        }
    py_exe = str(resolved["python_exe"])
    cli_path = str(resolved["cli_path"])
    if not Path(py_exe).is_file() or not Path(cli_path).is_file():
        return {
            "available": False,
            "status": "UNAVAILABLE",
            "page_url": "",
            "error": f"bridge executable or cli.py not found ({py_exe}, {cli_path})",
        }

    if resolved["cdp_fast_probe"]:
        cdp_ok, cdp_err = probe_cdp_port(
            resolved["cdp_url"],
            timeout_sec=resolved["cdp_probe_timeout_sec"],
            retries=min(1, resolved["connect_retries"]),
            backoff_sec=resolved["connect_backoff_sec"],
        )
        if not cdp_ok:
            append_advisor_log(
                repo,
                {
                    "stage": "health",
                    "round": 0,
                    "active_model": "",
                    "chat_url": "",
                    "elapsed_sec": 0.0,
                    "status": "CDP_OFFLINE",
                    "error": _format_error_excerpt(cdp_err),
                },
            )
            return {
                "available": False,
                "status": "NEED_HUMAN_BROWSER",
                "page_url": "",
                "error": f"CDP offline ({resolved['cdp_url']}): {cdp_err}",
            }

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [py_exe, cli_path, "--health"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_utf8_subprocess_env(),
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        elapsed = round(time.monotonic() - t0, 3)
        append_advisor_log(
            repo,
            {
                "stage": "health",
                "round": 0,
                "active_model": "",
                "chat_url": "",
                "elapsed_sec": elapsed,
                "status": "TIMEOUT",
                "error": "health check timed out",
            },
        )
        return {
            "available": False,
            "status": "TIMEOUT",
            "page_url": "",
            "error": "health check timed out",
        }
    except OSError as exc:
        return {
            "available": False,
            "status": "ERROR",
            "page_url": "",
            "error": f"{type(exc).__name__}: {exc}",
        }

    data = _parse_json_stdout(proc.stdout) or {}
    status = str(data.get("status") or ("OK" if proc.returncode == 0 else "ERROR"))
    logged_in = bool(data.get("logged_in", False))
    available = status == "OK" and logged_in
    return {
        "available": available,
        "status": status,
        "page_url": str(data.get("page_url") or ""),
        "error": str(data.get("error") or proc.stderr.strip() or ""),
    }


def ask_web(
    prompt: str,
    *,
    new_chat: bool = True,
    chat_url: str | None = None,
    cfg: dict[str, Any] | None = None,
    repo: Path | None = None,
    stage: str = "ask",
    round_num: int = 1,
    timeout_sec: int | None = None,
) -> dict[str, Any]:
    """Send a prompt to Gemini Web via cli.py and log structured metadata."""
    resolved = resolve_web_advisor_config({"web_advisor": cfg} if cfg and "web_advisor" not in cfg else cfg)
    if not resolved["enabled"]:
        return {
            "available": False,
            "status": "DISABLED",
            "text": "",
            "chat_url": str(chat_url or ""),
            "active_model": "",
            "elapsed_sec": 0.0,
            "error": "web_advisor is disabled",
        }

    py_exe = str(resolved["python_exe"])
    cli_path = str(resolved["cli_path"])
    effective_timeout = resolve_stage_timeout(
        resolved, stage=stage, explicit_timeout_sec=timeout_sec
    )
    model_pref = str(resolved["model_preference"])
    model_priority = resolved.get("model_priority") or []

    if not Path(py_exe).is_file() or not Path(cli_path).is_file():
        err = f"bridge executable or cli.py not found ({py_exe}, {cli_path})"
        append_advisor_log(
            repo,
            {
                "stage": stage,
                "round": round_num,
                "active_model": "",
                "chat_url": str(chat_url or ""),
                "timeout_sec": effective_timeout,
                "elapsed_sec": 0.0,
                "status": "UNAVAILABLE",
                "error": err,
            },
        )
        return {
            "available": False,
            "status": "UNAVAILABLE",
            "text": "",
            "chat_url": str(chat_url or ""),
            "active_model": "",
            "elapsed_sec": 0.0,
            "error": err,
        }

    if resolved["cdp_fast_probe"]:
        cdp_ok, cdp_err = probe_cdp_port(
            resolved["cdp_url"],
            timeout_sec=resolved["cdp_probe_timeout_sec"],
            retries=min(1, resolved["connect_retries"]),
            backoff_sec=resolved["connect_backoff_sec"],
        )
        if not cdp_ok:
            err = f"CDP offline ({resolved['cdp_url']}): {cdp_err}"
            append_advisor_log(
                repo,
                {
                    "stage": stage,
                    "round": round_num,
                    "active_model": "",
                    "chat_url": str(chat_url or ""),
                    "timeout_sec": effective_timeout,
                    "elapsed_sec": 0.0,
                    "status": "CDP_OFFLINE",
                    "error": _format_error_excerpt(err),
                },
            )
            return {
                "available": False,
                "status": "NEED_HUMAN_BROWSER",
                "text": "",
                "chat_url": str(chat_url or ""),
                "active_model": "",
                "elapsed_sec": 0.0,
                "error": err,
            }

    cmd = [
        py_exe,
        cli_path,
        "--mode",
        "prompt",
        "--prompt",
        str(prompt),
        "--timeout-sec",
        str(effective_timeout),
        "--model-pref",
        model_pref,
    ]
    if model_priority:
        cmd.extend(["--model-priority", ",".join(str(x) for x in model_priority)])
    if chat_url:
        cmd.extend(["--keep-chat", "--chat-url", str(chat_url)])
    elif new_chat:
        cmd.append("--new-chat")
    else:
        cmd.append("--keep-chat")

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_utf8_subprocess_env(),
            timeout=effective_timeout + 15,
        )
    except subprocess.TimeoutExpired:
        elapsed = round(time.monotonic() - t0, 3)
        err = f"web_advisor subprocess timed out after {effective_timeout + 15}s"
        append_advisor_log(
            repo,
            {
                "stage": stage,
                "round": round_num,
                "active_model": "",
                "chat_url": str(chat_url or ""),
                "timeout_sec": effective_timeout,
                "elapsed_sec": elapsed,
                "status": "TIMEOUT",
                "error": err,
            },
        )
        return {
            "available": False,
            "status": "TIMEOUT",
            "text": "",
            "chat_url": str(chat_url or ""),
            "active_model": "",
            "elapsed_sec": elapsed,
            "error": err,
        }
    except OSError as exc:
        elapsed = round(time.monotonic() - t0, 3)
        err = f"{type(exc).__name__}: {exc}"
        append_advisor_log(
            repo,
            {
                "stage": stage,
                "round": round_num,
                "active_model": "",
                "chat_url": str(chat_url or ""),
                "timeout_sec": effective_timeout,
                "elapsed_sec": elapsed,
                "status": "ERROR",
                "error": err,
            },
        )
        return {
            "available": False,
            "status": "ERROR",
            "text": "",
            "chat_url": str(chat_url or ""),
            "active_model": "",
            "elapsed_sec": elapsed,
            "error": err,
        }

    elapsed = round(time.monotonic() - t0, 3)
    data = _parse_json_stdout(proc.stdout) or {}
    status = str(data.get("status") or ("OK" if proc.returncode == 0 else "ERROR"))
    text = str(data.get("text") or "").strip()
    out_chat_url = str(data.get("chat_url") or chat_url or "")
    active_model = str(data.get("active_model") or "")
    error = str(data.get("error") or ("" if status == "OK" else proc.stderr.strip()))

    # Treat any refusal/soft-error phrase as unavailable and never feed it to Commander.
    soft_err = detect_soft_error(text)
    if soft_err is not None:
        status = "SOFT_ERROR"
        error = f"soft_error: {soft_err}"
        text = ""
        available = False
    elif status != "OK":
        text = ""
        available = False
    else:
        available = bool(text)

    append_advisor_log(
        repo,
        {
            "stage": stage,
            "round": round_num,
            "active_model": active_model,
            "chat_url": out_chat_url,
            "timeout_sec": effective_timeout,
            "elapsed_sec": elapsed,
            "status": status,
            "error": _format_error_excerpt(error) if error else "",
        },
    )
    return {
        "available": available,
        "status": status,
        "text": text,
        "chat_url": out_chat_url,
        "active_model": active_model,
        "elapsed_sec": elapsed,
        "error": error,
    }


def run_web_self_critique(
    draft_prompt: str,
    critique_prompt: str = "",
    *,
    cfg: dict[str, Any] | None = None,
    repo: Path | None = None,
    stage: str = "planning",
    timeout_sec: int | None = None,
) -> dict[str, Any]:
    """Run a 2-round Web Advisor self-critique session on a fresh chat_url.

    Round 1 (new_chat=True): outputs [FACTS_CHECK], [PLAN], [RISKS] while
    forbidding hallucinated files or APIs.
    Round 2 (new_chat=False, same chat_url): critiques Round 1 for over-design,
    missing edge cases, and ungrounded assumptions, then outputs the final
    actionable plan.
    """
    r1_prompt = (
        "You are a senior software architecture advisor. Strict grounding rule: "
        "NEVER invent or assume files, functions, classes, or APIs that are not "
        "explicitly present in the provided repository facts. Mark any unknown as "
        "NEEDS_VERIFICATION.\n\n"
        "Structure your response strictly with these three sections:\n"
        "[FACTS_CHECK]\n"
        "[PLAN]\n"
        "[RISKS]\n\n"
        + str(draft_prompt)
    )
    r1 = ask_web(
        r1_prompt,
        new_chat=True,
        chat_url=None,
        cfg=cfg,
        repo=repo,
        stage=stage,
        round_num=1,
        timeout_sec=timeout_sec,
    )
    if not r1.get("available"):
        return {
            "available": False,
            "status": str(r1.get("status") or "UNAVAILABLE"),
            "plan_text": "",
            "round1_text": "",
            "round2_text": "",
            "chat_url": str(r1.get("chat_url") or ""),
            "active_model": str(r1.get("active_model") or ""),
            "error": str(r1.get("error") or "round 1 unavailable"),
        }

    r2_instruction = critique_prompt.strip() or (
        "Critique your Round 1 plan above strictly: remove any over-engineering, "
        "flag any unverified assumptions, check edge cases and verification commands, "
        "and output a concise, final actionable implementation plan with exact file slices."
    )
    r2 = ask_web(
        r2_instruction,
        new_chat=False,
        chat_url=r1.get("chat_url") or None,
        cfg=cfg,
        repo=repo,
        stage=stage,
        round_num=2,
        timeout_sec=timeout_sec,
    )
    final_text = r2["text"] if r2.get("available") and r2.get("text") else r1["text"]
    final_chat_url = str(r2.get("chat_url") or r1.get("chat_url") or "")
    final_model = str(r2.get("active_model") or r1.get("active_model") or "")
    return {
        "available": True,
        "status": "OK",
        "plan_text": final_text,
        "round1_text": r1["text"],
        "round2_text": r2.get("text", ""),
        "chat_url": final_chat_url,
        "active_model": final_model,
        "error": "",
    }
