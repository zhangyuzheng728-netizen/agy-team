"""Offline read-only token usage aggregator for D:\\agy-team (.agent_team/usage.jsonl)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
from typing import Any

import protocol

RECORDED_ESTIMATE_DISCLAIMER = (
    "仅统计本仓库 usage.jsonl 本地记录估算，不代表账户真实余量或最终账单。"
)
_DEFAULT_PRICING_REFERENCE: dict[str, Any] = {
    "disclaimer": "仅为本机可编辑参考牌价与缓存倍数假设，非服务端最终计费规则。",
    "currency": "USD",
    "unit": "per_million_tokens",
    "cache_read_multiplier": 0.1,
    "default": {"input_per_million": 1.25, "output_per_million": 10.0},
    "models": {},
}


def normalize_exclude_run_ids(value: Any) -> set[str]:
    """Accept a string, comma/space separated string, or iterable of run_ids."""
    if value is None:
        return set()
    if isinstance(value, str):
        parts = value.replace(",", " ").split()
        return {p.strip() for p in parts if p.strip()}
    if isinstance(value, (list, tuple, set)):
        out: set[str] = set()
        for item in value:
            if isinstance(item, str):
                for p in item.replace(",", " ").split():
                    if p.strip():
                        out.add(p.strip())
        return out
    return set()


def load_pricing_reference(repo: Path | str | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Load editable reference pricing assumptions from team config, with safe defaults."""
    if not isinstance(cfg, dict):
        try:
            cfg = protocol.load_team_config(repo) if repo is not None else protocol.load_team_config()
        except Exception:
            cfg = {}
    raw = cfg.get("pricing_reference") if isinstance(cfg, dict) else None
    merged = dict(_DEFAULT_PRICING_REFERENCE)
    if isinstance(raw, dict):
        merged.update(raw)
        if not isinstance(merged.get("default"), dict):
            merged["default"] = dict(_DEFAULT_PRICING_REFERENCE["default"])
        if not isinstance(merged.get("models"), dict):
            merged["models"] = {}
    return merged


def _pricing_rates(model: str, effort: str, pricing: dict[str, Any]) -> tuple[float, float, float]:
    models = pricing.get("models") if isinstance(pricing.get("models"), dict) else {}
    default = pricing.get("default") if isinstance(pricing.get("default"), dict) else {}
    candidate = None
    base_model = model.rsplit("-", 1)[0] if model else model
    lookup_keys = [f"{model} ({effort})", model, base_model]
    if model and "-" in model:
        lookup_keys.append(model.rsplit("-", 1)[0])
    for key in lookup_keys:
        val = models.get(key)
        if isinstance(val, dict):
            candidate = val
            break
    if candidate is None:
        candidate = default
    try:
        input_rate = float(candidate.get("input_per_million", default.get("input_per_million", 1.25)))
    except (TypeError, ValueError):
        input_rate = 1.25
    try:
        output_rate = float(candidate.get("output_per_million", default.get("output_per_million", 10.0)))
    except (TypeError, ValueError):
        output_rate = 10.0
    try:
        multiplier = float(pricing.get("cache_read_multiplier", 0.1))
    except (TypeError, ValueError):
        multiplier = 0.1
    try:
        cache_rate = float(candidate.get("cache_read_per_million", input_rate * multiplier))
    except (TypeError, ValueError):
        cache_rate = input_rate * multiplier
    return max(0.0, input_rate), max(0.0, cache_rate), max(0.0, output_rate)


def estimate_record_usd(rec: dict[str, Any], pricing: dict[str, Any]) -> float:
    model = str(rec.get("model") or "auto")
    effort = str(rec.get("effort") or "default")
    input_rate, cache_rate, output_rate = _pricing_rates(model, effort, pricing)
    fresh = _safe_int(rec.get("fresh_in"))
    cache = _safe_int(rec.get("cache_read"))
    out = _safe_int(rec.get("output_tokens"))
    return round(
        (fresh * input_rate + cache * cache_rate + out * output_rate) / 1_000_000.0,
        6,
    )


def _new_estimate_bucket() -> dict[str, Any]:
    bucket = _new_bucket()
    bucket["estimated_usd"] = 0.0
    return bucket


def _add_estimate(bucket: dict[str, Any], rec: dict[str, Any], pricing: dict[str, Any]) -> None:
    _add_to_bucket(bucket, rec)
    bucket["estimated_usd"] = round(bucket.get("estimated_usd", 0.0) + estimate_record_usd(rec, pricing), 6)


def summarize_recorded_windows(
    records: list[dict[str, Any]],
    *,
    now_utc: datetime | None = None,
    exclude_run_ids: Any = None,
    pricing_reference: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Single source of truth for local recorded 5h/7d usage and reference estimate."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    pricing = pricing_reference if isinstance(pricing_reference, dict) else dict(_DEFAULT_PRICING_REFERENCE)
    excluded = normalize_exclude_run_ids(exclude_run_ids)
    windows: dict[str, Any] = {}
    for key, hours in (("5h", 5.0), ("7d", 168.0)):
        cutoff = now - timedelta(hours=hours)
        windows[key] = {
            "label": "近 5 小时" if key == "5h" else "近 7 天",
            "hours": hours,
            "cutoff_utc": cutoff.isoformat(timespec="seconds"),
            "totals": _new_estimate_bucket(),
            "by_phase": {},
            "by_role": {},
            "by_model": {},
        }
    for rec in records:
        if not isinstance(rec, dict):
            continue
        run_id = str(rec.get("run_id") or "")
        if run_id and run_id in excluded:
            continue
        ts = _parse_iso(rec.get("ts"))
        if ts is None:
            continue
        phase = str(rec.get("phase") or "unknown")
        role = str(rec.get("role") or "unknown")
        model_key = f"{str(rec.get('model') or 'auto')} ({str(rec.get('effort') or 'default')})"
        for key, hours in (("5h", 5.0), ("7d", 168.0)):
            window = windows[key]
            if ts < now - timedelta(hours=hours):
                continue
            _add_estimate(window["totals"], rec, pricing)
            _add_estimate(window["by_phase"].setdefault(phase, _new_estimate_bucket()), rec, pricing)
            _add_estimate(window["by_role"].setdefault(role, _new_estimate_bucket()), rec, pricing)
            _add_estimate(window["by_model"].setdefault(model_key, _new_estimate_bucket()), rec, pricing)
    return {
        "disclaimer": RECORDED_ESTIMATE_DISCLAIMER,
        "exclude_run_ids": sorted(excluded),
        "pricing_reference": pricing,
        "windows": windows,
    }


def _parse_iso(ts: Any) -> datetime | None:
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


def _ratio(fresh_in: int, cache_read: int) -> float | None:
    denom = fresh_in + cache_read
    if denom <= 0:
        return None
    return round(cache_read / denom, 4)


def _safe_int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    return 0


def _fmt_pct(ratio: float | None) -> str:
    if ratio is None:
        return "UNKNOWN"
    return f"{ratio * 100:.1f}%"


def _collect_approved_task_ids(state: dict[str, Any] | None) -> set[str]:
    approved: set[str] = set()
    if not isinstance(state, dict):
        return approved
    for task in state.get("tasks") or []:
        if isinstance(task, dict) and task.get("status") == "DONE" and task.get("id"):
            approved.add(str(task["id"]))
    for phase in state.get("phases") or []:
        if not isinstance(phase, dict):
            continue
        for task in phase.get("tasks") or []:
            if isinstance(task, dict) and task.get("status") == "DONE" and task.get("id"):
                approved.add(str(task["id"]))
    return approved


def _new_bucket() -> dict[str, Any]:
    return {
        "runs": 0,
        "calls": 0,
        "fresh_in": 0,
        "cache_read": 0,
        "output_tokens": 0,
        "cache_hit_ratio": None,
    }


def _add_to_bucket(bucket: dict[str, Any], rec: dict[str, Any]) -> None:
    bucket["runs"] += 1
    bucket["calls"] += _safe_int(rec.get("calls"))
    bucket["fresh_in"] += _safe_int(rec.get("fresh_in"))
    bucket["cache_read"] += _safe_int(rec.get("cache_read"))
    bucket["output_tokens"] += _safe_int(rec.get("output_tokens"))
    bucket["cache_hit_ratio"] = _ratio(bucket["fresh_in"], bucket["cache_read"])


def summarize_usage(
    records: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    *,
    window_hours: float = 5.0,
    now_utc: datetime | None = None,
    exclude_run_ids: Any = None,
    pricing_reference: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize usage.jsonl records across all 8 audit dimensions + local 5h/7d estimate."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = now - timedelta(hours=max(0.1, float(window_hours)))
    excluded = normalize_exclude_run_ids(exclude_run_ids)
    pricing = pricing_reference if isinstance(pricing_reference, dict) else dict(_DEFAULT_PRICING_REFERENCE)
    approved_ids = _collect_approved_task_ids(state)

    totals = _new_bucket()
    by_role: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_task: dict[str, dict[str, Any]] = {}
    rolling_by_model: dict[str, dict[str, Any]] = {}
    rolling_totals = _new_bucket()
    wasted_totals = _new_bucket()
    wasted_by_reason: dict[str, dict[str, Any]] = {}

    ranked_runs: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("run_id") or "") in excluded:
            continue
        _add_to_bucket(totals, rec)

        role = str(rec.get("role") or "unknown")
        role_bucket = by_role.setdefault(role, _new_bucket())
        _add_to_bucket(role_bucket, rec)

        model = str(rec.get("model") or "auto")
        effort = str(rec.get("effort") or "default")
        model_key = f"{model} ({effort})"
        model_bucket = by_model.setdefault(model_key, _new_bucket())
        _add_to_bucket(model_bucket, rec)

        tid = str(rec.get("task_id") or "unknown")
        task_bucket = by_task.setdefault(
            tid,
            {
                **_new_bucket(),
                "max_round": 0,
                "approved": tid in approved_ids,
            },
        )
        _add_to_bucket(task_bucket, rec)
        rnum = _safe_int(rec.get("round"))
        if rnum > task_bucket["max_round"]:
            task_bucket["max_round"] = rnum

        ts_dt = _parse_iso(rec.get("ts"))
        if ts_dt is not None and ts_dt >= cutoff:
            _add_to_bucket(rolling_totals, rec)
            rm_bucket = rolling_by_model.setdefault(model_key, _new_bucket())
            _add_to_bucket(rm_bucket, rec)

        status = str(rec.get("status") or "UNKNOWN")
        retry_reason = str(rec.get("retry_reason") or "").strip()
        is_retry = bool(rec.get("is_retry"))
        if status != "DONE" or is_retry or retry_reason:
            _add_to_bucket(wasted_totals, rec)
            reason_key = retry_reason or f"status:{status}"
            wb = wasted_by_reason.setdefault(reason_key, _new_bucket())
            _add_to_bucket(wb, rec)

        fresh = _safe_int(rec.get("fresh_in"))
        out = _safe_int(rec.get("output_tokens"))
        ranked_runs.append(
            {
                "run_id": str(rec.get("run_id") or ""),
                "task_id": tid,
                "role": role,
                "round": rnum,
                "model": model,
                "effort": effort,
                "status": status,
                "calls": _safe_int(rec.get("calls")),
                "fresh_in": fresh,
                "cache_read": _safe_int(rec.get("cache_read")),
                "output_tokens": out,
                "cache_hit_ratio": _ratio(fresh, _safe_int(rec.get("cache_read"))),
            }
        )

    ranked_runs.sort(key=lambda r: (r["fresh_in"] + r["output_tokens"], r["output_tokens"]), reverse=True)
    top5_runs = ranked_runs[:5]

    approved_task_buckets = [b for tid, b in by_task.items() if tid in approved_ids and b["runs"] > 0]
    approved_count = len(approved_task_buckets)
    if approved_count > 0:
        approved_task_avg = {
            "approved_tasks": approved_count,
            "calls": round(sum(b["calls"] for b in approved_task_buckets) / approved_count, 2),
            "fresh_in": round(sum(b["fresh_in"] for b in approved_task_buckets) / approved_count, 1),
            "cache_read": round(sum(b["cache_read"] for b in approved_task_buckets) / approved_count, 1),
            "output_tokens": round(sum(b["output_tokens"] for b in approved_task_buckets) / approved_count, 1),
        }
    else:
        approved_task_avg = {
            "approved_tasks": 0,
            "calls": 0.0,
            "fresh_in": 0.0,
            "cache_read": 0.0,
            "output_tokens": 0.0,
        }

    return {
        "totals": totals,
        "top5_runs": top5_runs,
        "by_role": by_role,
        "by_model": by_model,
        "by_task": by_task,
        "rolling_window": {
            "window_hours": window_hours,
            "cutoff_utc": cutoff.isoformat(timespec="seconds"),
            "totals": rolling_totals,
            "by_model": rolling_by_model,
            "quota_formula_note": "UNKNOWN (official individual quota weights are undisclosed; proxy metrics only)",
        },
        "approved_task_avg": approved_task_avg,
        "wasted_retries": {
            "totals": wasted_totals,
            "by_reason": wasted_by_reason,
        },
        "recorded_windows": summarize_recorded_windows(
            records,
            now_utc=now,
            exclude_run_ids=excluded,
            pricing_reference=pricing,
        ),
    }


def format_text_report(summary: dict[str, Any], repo: Path | str | None = None) -> str:
    totals = summary["totals"]
    lines: list[str] = []
    header = f"agy-team Token Usage Report ({repo})" if repo else "agy-team Token Usage Report"
    lines.append(header)
    lines.append("=" * len(header))

    lines.append(f"Disclaimer: {RECORDED_ESTIMATE_DISCLAIMER}")
    if totals["runs"] == 0:
        lines.append("No usage records found in .agent_team/usage.jsonl yet.")
        lines.append(f"Total Cache Hit Ratio: {_fmt_pct(totals['cache_hit_ratio'])}")
        return "\n".join(lines)

    lines.append(
        f"Totals: runs={totals['runs']} calls={totals['calls']} "
        f"fresh_in={totals['fresh_in']:,} cache_read={totals['cache_read']:,} "
        f"output_tokens={totals['output_tokens']:,} cache_hit={_fmt_pct(totals['cache_hit_ratio'])}"
    )

    lines.append("\n[1] Top 5 Single Runs")
    for idx, r in enumerate(summary["top5_runs"], start=1):
        lines.append(
            f"  {idx}. {r['run_id'] or r['task_id']} ({r['role']}, {r['model']}/{r['effort']}, {r['status']}): "
            f"calls={r['calls']} fresh_in={r['fresh_in']:,} cache_read={r['cache_read']:,} out={r['output_tokens']:,}"
        )

    lines.append("\n[2] By Role")
    for role, b in sorted(summary["by_role"].items()):
        lines.append(
            f"  - {role}: runs={b['runs']} calls={b['calls']} "
            f"fresh_in={b['fresh_in']:,} cache_read={b['cache_read']:,} "
            f"out={b['output_tokens']:,} hit={_fmt_pct(b['cache_hit_ratio'])}"
        )

    lines.append("\n[3] By Model")
    for mkey, b in sorted(summary["by_model"].items()):
        lines.append(
            f"  - {mkey}: runs={b['runs']} calls={b['calls']} "
            f"fresh_in={b['fresh_in']:,} cache_read={b['cache_read']:,} "
            f"out={b['output_tokens']:,} hit={_fmt_pct(b['cache_hit_ratio'])}"
        )

    lines.append("\n[4] By Task")
    for tid, b in sorted(summary["by_task"].items()):
        tag = "APPROVED" if b.get("approved") else "OPEN/META"
        lines.append(
            f"  - {tid} [{tag} r{b.get('max_round', 0)}]: runs={b['runs']} calls={b['calls']} "
            f"fresh_in={b['fresh_in']:,} cache_read={b['cache_read']:,} out={b['output_tokens']:,}"
        )

    lines.append(f"\n[5] Overall Cache Hit Ratio: {_fmt_pct(totals['cache_hit_ratio'])}")

    rw = summary["rolling_window"]
    rwt = rw["totals"]
    lines.append(f"\n[6] Rolling {rw['window_hours']}h Window (proxy; quota weights UNKNOWN)")
    lines.append(
        f"  Totals: runs={rwt['runs']} calls={rwt['calls']} fresh_in={rwt['fresh_in']:,} "
        f"cache_read={rwt['cache_read']:,} out={rwt['output_tokens']:,}"
    )
    for mkey, b in sorted(rw["by_model"].items()):
        lines.append(
            f"  - {mkey}: runs={b['runs']} calls={b['calls']} "
            f"fresh_in={b['fresh_in']:,} cache_read={b['cache_read']:,} out={b['output_tokens']:,}"
        )

    avg = summary["approved_task_avg"]
    lines.append("\n[7] Average Cost per APPROVED Task")
    if avg["approved_tasks"] > 0:
        lines.append(
            f"  approved_tasks={avg['approved_tasks']} calls={avg['calls']} "
            f"fresh_in={avg['fresh_in']:,.1f} cache_read={avg['cache_read']:,.1f} "
            f"out={avg['output_tokens']:,.1f}"
        )
    else:
        lines.append("  No APPROVED tasks with usage records yet.")

    wr = summary["wasted_retries"]
    wrt = wr["totals"]
    lines.append("\n[8] Wasted Retries / Failures")
    lines.append(
        f"  Totals: runs={wrt['runs']} calls={wrt['calls']} fresh_in={wrt['fresh_in']:,} "
        f"cache_read={wrt['cache_read']:,} out={wrt['output_tokens']:,}"
    )
    for reason, b in sorted(wr["by_reason"].items()):
        lines.append(
            f"  - {reason}: runs={b['runs']} calls={b['calls']} "
            f"fresh_in={b['fresh_in']:,} out={b['output_tokens']:,}"
        )

    rw_est = summary.get("recorded_windows")
    if isinstance(rw_est, dict) and isinstance(rw_est.get("windows"), dict):
        lines.extend(_format_recorded_windows_lines(rw_est))
    return "\n".join(lines)


def _format_bucket_line(bucket: dict[str, Any]) -> str:
    return (
        f"runs={bucket.get('runs', 0)} calls={bucket.get('calls', 0)} "
        f"fresh_in={bucket.get('fresh_in', 0):,} cache_read={bucket.get('cache_read', 0):,} "
        f"out={bucket.get('output_tokens', 0):,} hit={_fmt_pct(bucket.get('cache_hit_ratio'))} "
        f"est_usd=${bucket.get('estimated_usd', 0.0):.4f}"
    )


def _format_recorded_windows_lines(summary_windows: dict[str, Any]) -> list[str]:
    lines = [
        "",
        "[9] Recorded 5h/7d Local Estimate (Reference Only)",
        f"  DISCLAIMER: {summary_windows.get('disclaimer') or RECORDED_ESTIMATE_DISCLAIMER}",
    ]
    excluded = summary_windows.get("exclude_run_ids") or []
    if excluded:
        lines.append(f"  Excluded run_ids ({len(excluded)}): {', '.join(str(x) for x in excluded)}")
    windows = summary_windows.get("windows") if isinstance(summary_windows.get("windows"), dict) else {}
    for key in ("5h", "7d"):
        win = windows.get(key) if isinstance(windows.get(key), dict) else {}
        lines.append(f"  - {win.get('label', key)} ({key}): {_format_bucket_line(win.get('totals', {}))}")
        for label, dim in (("By Phase", "by_phase"), ("By Role", "by_role"), ("By Model", "by_model")):
            buckets = win.get(dim) if isinstance(win.get(dim), dict) else {}
            if buckets:
                lines.append(f"    {label}:")
                for name, b in sorted(buckets.items()):
                    lines.append(f"      - {name}: {_format_bucket_line(b)}")
    return lines


def build_live_frame(
    repo: Path | str,
    *,
    exclude_run_ids: Any = None,
    pricing_reference: dict[str, Any] | None = None,
) -> dict[str, Any]:
    repo_path = Path(repo).resolve()
    live = protocol.read_live_status(repo_path)
    records = protocol.read_usage_records(repo_path)
    pricing = (
        pricing_reference
        if isinstance(pricing_reference, dict)
        else load_pricing_reference(repo_path)
    )
    windows = summarize_recorded_windows(
        records,
        exclude_run_ids=exclude_run_ids,
        pricing_reference=pricing,
    )
    return {
        "live_status_path": str(protocol.live_status_path(repo_path)),
        "live_status_found": live is not None,
        "live_status": live or {},
        "recorded_windows": windows,
    }


def format_live_status_frame(frame: dict[str, Any]) -> str:
    lines = ["=== agy-team Live Status ==="]
    if not frame.get("live_status_found"):
        lines.append(f"live_status.json 未找到（{frame.get('live_status_path', '')}），尚未开始运行或尚未写入。")
    else:
        live = frame.get("live_status") or {}
        lines.extend(
            [
                f"状态: {live.get('human_action', '')}（{live.get('state_source', '')}）",
                f"阶段/任务: {live.get('phase', '')} {live.get('phase_progress', '')} | task={live.get('task_id', '')} role={live.get('role', '')} model={live.get('model', '')}",
                f"目标: {live.get('detail_target', '') or '-'} | 步骤耗时: {live.get('step_elapsed_sec', 0)}s | 心跳: {live.get('heartbeat_at', '')}",
                f"已记录用量: calls={live.get('cum_recorded_calls', 0)} fresh_in={live.get('cum_recorded_fresh_in', 0)} cache_hit={live.get('cum_recorded_cache_hit_pct', 0)}%",
                f"最近事件: {'; '.join(str(e) for e in (live.get('last_events') or [])[:5]) or '-'}",
            ]
        )
    windows = frame.get("recorded_windows") if isinstance(frame.get("recorded_windows"), dict) else {}
    lines.append(f"DISCLAIMER: {windows.get('disclaimer') or RECORDED_ESTIMATE_DISCLAIMER}")
    for key in ("5h", "7d"):
        win = (windows.get("windows") or {}).get(key) or {}
        lines.append(f"{win.get('label', key)}记录: {_format_bucket_line(win.get('totals', {}))}")
    return "\n".join(lines)


def format_compact_markdown(summary: dict[str, Any]) -> str:
    totals = summary["totals"]
    lines = [
        "## Token Usage Summary",
        "",
    ]
    if totals["runs"] == 0:
        lines.append("- No `.agent_team/usage.jsonl` records captured.")
        lines.append("")
        return "\n".join(lines)

    avg = summary["approved_task_avg"]
    wrt = summary["wasted_retries"]["totals"]
    lines.extend(
        [
            f"- Totals: `runs={totals['runs']}`, `calls={totals['calls']}`, "
            f"`fresh_in={totals['fresh_in']:,}`, `cache_read={totals['cache_read']:,}`, "
            f"`output_tokens={totals['output_tokens']:,}`, `cache_hit={_fmt_pct(totals['cache_hit_ratio'])}`",
            f"- Approved task avg ({avg['approved_tasks']} task(s)): "
            f"`calls={avg['calls']}`, `fresh_in={avg['fresh_in']:,.1f}`, "
            f"`cache_read={avg['cache_read']:,.1f}`, `output_tokens={avg['output_tokens']:,.1f}`",
            f"- Wasted retries/failures: `runs={wrt['runs']}`, `calls={wrt['calls']}`, "
            f"`fresh_in={wrt['fresh_in']:,}`, `output_tokens={wrt['output_tokens']:,}`",
            "",
            "| Role | Runs | Calls | Fresh In | Cache Read | Output | Cache Hit |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for role, b in sorted(summary["by_role"].items()):
        lines.append(
            f"| `{role}` | {b['runs']} | {b['calls']} | {b['fresh_in']:,} | "
            f"{b['cache_read']:,} | {b['output_tokens']:,} | {_fmt_pct(b['cache_hit_ratio'])} |"
        )
    lines.append("")
    lines.append(f"> Note: {RECORDED_ESTIMATE_DISCLAIMER} Official quota weight formula is `UNKNOWN`; figures reflect local token telemetry only.")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only offline token usage report for agy-team.")
    parser.add_argument("--repo", required=True, help="Target repository containing .agent_team/.")
    parser.add_argument("--window-hours", type=float, default=5.0, help="Rolling window hours (default: 5.0).")
    parser.add_argument("--json", action="store_true", help="Print structured JSON summary.")
    parser.add_argument("--exclude-run-ids", nargs="*", default=[], help="Exclude local run_id(s) from stats.")
    parser.add_argument("--watch", action="store_true", help="Continuously render local live_status.json (zero LLM/network).")
    parser.add_argument("--interval", type=float, default=2.0, help="Watch refresh interval seconds (default 2).")
    parser.add_argument("--once", action="store_true", help="Render one live_status frame and exit 0.")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    excluded = normalize_exclude_run_ids(args.exclude_run_ids)
    pricing = load_pricing_reference(repo)
    if args.watch or args.once:
        once = args.once or not args.watch
        while True:
            frame = build_live_frame(repo, exclude_run_ids=excluded, pricing_reference=pricing)
            if args.json:
                print(json.dumps(frame, ensure_ascii=False, indent=2), flush=True)
            else:
                print(format_live_status_frame(frame), flush=True)
            if once:
                return 0
            try:
                time.sleep(max(0.1, float(args.interval)))
            except KeyboardInterrupt:
                return 0
    records = protocol.read_usage_records(repo)
    state = protocol.load_state(repo)
    summary = summarize_usage(
        records,
        state,
        window_hours=args.window_hours,
        exclude_run_ids=excluded,
        pricing_reference=pricing,
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_text_report(summary, repo=repo))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
