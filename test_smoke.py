"""Smoke tests for D:\\agy-team using stdlib unittest and a mock agy CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

TEAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEAM_DIR))

import agy_runner  # noqa: E402
from agy_runner import run_agy  # noqa: E402
import commander  # noqa: E402
import protocol  # noqa: E402

MOCK_AGY_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    from pathlib import Path
    import sys

    def get_opt(args, flag, default=None):
        if flag in args:
            idx = args.index(flag)
            if idx + 1 < len(args):
                return args[idx + 1]
        return default

    def emit_stream(conv_id, response_text):
        print("warning: --mode plan has no effect while slash command expansion is disabled.", flush=True)
        print(json.dumps({"event": "init", "conversation_id": conv_id, "init": {"cwd": os.getcwd()}}), flush=True)
        print(json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "step_index": 1,
                "state": "ACTIVE",
                "step_type": "agent_response",
                "text_delta": response_text,
            },
        }), flush=True)
        print(json.dumps({
            "event": "result",
            "result": {
                "conversation_id": conv_id,
                "status": "SUCCESS",
                "response": response_text,
                "duration_seconds": 0.05,
                "num_turns": 1,
            },
        }), flush=True)

    args = sys.argv[1:]
    prompt = get_opt(args, "-p", "")
    mode = get_opt(args, "--mode", "")
    out_fmt = get_opt(args, "--output-format", "text")
    resume = get_opt(args, "--resume", None)

    log_path = os.environ.get("MOCK_AGY_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "argv": args,
                "cwd": os.getcwd(),
                "mode": mode,
                "resume": resume,
                "out_fmt": out_fmt,
                "prompt": prompt,
            }, ensure_ascii=False) + "\\n")

    if os.environ.get("MOCK_AGY_MODE") == "schema_probe":
        if out_fmt == "json":
            print("warning: --mode plan has no effect while slash command expansion is disabled.")
            print(json.dumps({
                "conversation_id": "conv-json-probe",
                "status": "SUCCESS",
                "response": "OK\\n",
                "duration_seconds": 0.02,
                "num_turns": 1,
            }))
        else:
            emit_stream("conv-stream-probe", "OK\\n")
        raise SystemExit(0)

    repo = Path(os.getcwd())
    app_file = repo / "app.txt"

    if "You are the Commander architect." in prompt:
        rev_tag = " (REVISED: edge tests)" if "HUMAN REVISION FEEDBACK" in prompt else ""
        bp = {
            "blueprint_markdown": (
                f"# Master Blueprint{rev_tag}\\n\\n"
                "## Architecture & Benchmarks\\n"
                "- Reference: Apple Design / HIG, Linear, Vercel.\\n\\n"
                "## Phases\\n"
                "### P1: Core module (`light`)\\n- Scope: Create p1.txt\\n"
                "### P2: Follow-up module (`standard`)\\n- Scope: Create p2.txt\\n"
            ),
            "phases": [
                {
                    "id": "P1",
                    "title": "Core module",
                    "scope": "Create p1.txt",
                    "interfaces": "p1.txt",
                    "verification": "file exists",
                    "tier": "light",
                },
                {
                    "id": "P2",
                    "title": "Follow-up module",
                    "scope": "Create p2.txt",
                    "interfaces": "p2.txt",
                    "verification": "file exists",
                    "tier": "standard",
                },
            ],
        }
        emit_stream("conv-blueprint", json.dumps(bp))
    elif "You are the Commander planner." in prompt:
        if os.environ.get("MOCK_AGY_SCENARIO") == "blueprint_two_phases":
            if "Execute phase P1" in prompt:
                plan = {"tasks": [{"id": "P1-T1", "title": "Write p1.txt", "instructions": "Create p1.txt", "acceptance": "p1.txt exists", "tier": "light"}]}
            else:
                plan = {"tasks": [{"id": "P2-T1", "title": "Write p2.txt", "instructions": "Create p2.txt", "acceptance": "p2.txt exists", "tier": "standard"}]}
        elif os.environ.get("MOCK_AGY_SCENARIO") == "tier_escalation":
            plan = {
                "tasks": [
                    {
                        "id": "T1",
                        "title": "Small helper edit",
                        "instructions": "Add helper to app.txt.",
                        "acceptance": "Passes 3-round escalation review.",
                        "tier": "light",
                        "tier_reason": "simple single-file edit",
                    }
                ]
            }
        elif os.environ.get("MOCK_AGY_SCENARIO") in ("single_approve", "late_human_note", "final_verify_rework"):
            plan = {
                "tasks": [
                    {
                        "id": "T1",
                        "title": "Implement calc.py",
                        "instructions": "Create calc.py with unit tests.",
                        "acceptance": "All ops and zero-division guard pass.",
                    }
                ]
            }
        else:
            plan = {
                "tasks": [
                    {
                        "id": "T1",
                        "title": "Update app.txt step 1",
                        "instructions": "Append step 1 update to app.txt.",
                        "acceptance": "app.txt updated and human directive applied.",
                    },
                    {
                        "id": "T2",
                        "title": "Update app.txt step 2",
                        "instructions": "Append step 2 update to app.txt.",
                        "acceptance": "app.txt passes review.",
                    },
                ]
            }
        emit_stream("conv-planner", json.dumps(plan))
    elif "You are the read-only Reviewer" in prompt:
        scenario = os.environ.get("MOCK_AGY_SCENARIO")
        if scenario == "blueprint_two_phases":
            emit_stream("conv-bp-rev", "VERDICT: APPROVE\\nModified files verified, handoff ready.\\n")
        elif scenario == "tier_escalation":
            if "performing FINAL_VERIFY" in prompt or "task T1 (round 3)" in prompt:
                emit_stream("conv-tier-rev-ok", "VERDICT: APPROVE\\nPassed on heavy tier.\\n")
            else:
                emit_stream("conv-tier-rev-rework", "VERDICT: REVISE\\nPlease improve.\\n")
        elif scenario == "single_approve":
            emit_stream("conv-t1-rev-ok", "VERDICT: APPROVE\\nLooks good.\\n")
        elif scenario == "final_verify_rework":
            if "performing FINAL_VERIFY" in prompt:
                marker = Path(os.environ["MOCK_FV_MARKER"])
                if not marker.exists():
                    marker.write_text("seen", encoding="utf-8")
                    emit_stream("conv-fv-r1", "VERDICT: REVISE\\nMissing edge test.\\n")
                else:
                    emit_stream("conv-fv-r2", "VERDICT: APPROVE\\nAll verified.\\n")
            else:
                emit_stream("conv-t1-rev-ok", "VERDICT: APPROVE\\nTask looks good.\\n")
        elif scenario == "late_human_note":
            if "task T1 (round 1)" in prompt:
                inbox = repo / ".agent_team" / "inbox_human.md"
                inbox.write_text("补充要求：增加 power(a, b) 及测试\\n", encoding="utf-8")
            emit_stream("conv-late-rev", "VERDICT: APPROVE\\nLooks good.\\n")
        elif "task T1 (round 1)" in prompt:
            inbox = repo / ".agent_team" / "inbox_human.md"
            inbox.write_text("HUMAN_DIRECTIVE: include token XYZ-99\\n", encoding="utf-8")
            emit_stream("conv-t1-rev1", "VERDICT: REVISE\\nPlease refine app.txt.\\n")
        elif "task T1 (round 2)" in prompt:
            emit_stream("conv-t1-rev2", "VERDICT: APPROVE\\nAll good.\\n")
        else:
            emit_stream("conv-t2-rev", "VERDICT: REVISE\\nStill needs work.\\n")
    elif "Task ID: P1-T1" in prompt:
        (repo / "p1.txt").write_text("phase 1 done\\n", encoding="utf-8")
        emit_stream(resume or "conv-p1-code", "Created p1.txt.\\n")
    elif "Task ID: P2-T1" in prompt:
        (repo / "p2.txt").write_text("phase 2 done\\n", encoding="utf-8")
        emit_stream(resume or "conv-p2-code", "Created p2.txt.\\n")
    elif "Task ID: T1 (round 1)" in prompt:
        existing = app_file.read_text(encoding="utf-8") if app_file.exists() else ""
        app_file.write_text(existing + "t1-r1\\n", encoding="utf-8")
        emit_stream("conv-t1-code", "Updated app.txt for T1 round 1.\\n")
    elif "Task ID: T1 (round 2)" in prompt:
        existing = app_file.read_text(encoding="utf-8") if app_file.exists() else ""
        app_file.write_text(existing + "t1-r2 XYZ-99\\n", encoding="utf-8")
        emit_stream(resume or "conv-t1-code", "Refined app.txt for T1 round 2 with XYZ-99.\\n")
    elif "Task ID: T1 (round 3)" in prompt:
        existing = app_file.read_text(encoding="utf-8") if app_file.exists() else ""
        app_file.write_text(existing + "t1-r3\\n", encoding="utf-8")
        emit_stream(resume or "conv-t1-code", "Refined app.txt for T1 round 3.\\n")
    elif "Task ID: T2" in prompt:
        existing = app_file.read_text(encoding="utf-8") if app_file.exists() else ""
        app_file.write_text(existing + "t2-attempt\\n", encoding="utf-8")
        emit_stream(resume or "conv-t2-code", "Attempted T2.\\n")
    else:
        emit_stream("conv-default", "OK\\n")
    """
)


def _init_temp_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo / "app.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _write_per_task_review_config(repo: Path) -> None:
    cfg_dir = repo / ".agent_team"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "review_policy_single": "per_task",
                "review_policy_blueprint": "per_task",
            }
        ),
        encoding="utf-8",
    )


class AgyTeamSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_disable_web_advisor = os.environ.get("AGY_TEAM_DISABLE_WEB_ADVISOR")
        os.environ["AGY_TEAM_DISABLE_WEB_ADVISOR"] = "1"

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._prev_disable_web_advisor is None:
            os.environ.pop("AGY_TEAM_DISABLE_WEB_ADVISOR", None)
        else:
            os.environ["AGY_TEAM_DISABLE_WEB_ADVISOR"] = cls._prev_disable_web_advisor

    def test_agy_runner_parses_json_and_stream_json_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mock_script = Path(tmp) / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            old_mode = os.environ.get("MOCK_AGY_MODE")
            os.environ["MOCK_AGY_MODE"] = "schema_probe"
            try:
                rc1, text1, cid1, err1 = run_agy(
                    "Reply OK",
                    cwd=tmp,
                    mode="plan",
                    timeout=10,
                    stream=False,
                    agy_bin=str(mock_script),
                    print_progress=False,
                )
                self.assertEqual((rc1, text1, cid1, err1), (0, "OK\n", "conv-json-probe", ""))

                rc2, text2, cid2, err2 = run_agy(
                    "Reply OK",
                    cwd=tmp,
                    mode="plan",
                    timeout=10,
                    stream=True,
                    agy_bin=str(mock_script),
                    print_progress=False,
                )
                self.assertEqual((rc2, text2, cid2, err2), (0, "OK\n", "conv-stream-probe", ""))
            finally:
                if old_mode is None:
                    os.environ.pop("MOCK_AGY_MODE", None)
                else:
                    os.environ["MOCK_AGY_MODE"] = old_mode

    def test_full_mock_orchestration_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            _write_per_task_review_config(repo)

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal",
                        "Update app.txt safely",
                        "--phase-mode",
                        "single",
                        "--max-rounds",
                        "2",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                code_rc = code_proc.wait(timeout=10)
                review_rc = review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()

            self.assertEqual(cmd_proc.returncode, 2, f"commander stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            self.assertEqual(code_rc, 0)
            self.assertEqual(review_rc, 0)

            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "NEED_HUMAN")
            self.assertEqual(state["tasks"][0]["id"], "T1")
            self.assertEqual(state["tasks"][0]["status"], "DONE")
            self.assertIn("T2", state["need_human_reason"])
            self.assertIn("max rounds", state["need_human_reason"].lower())

            calls = [
                json.loads(line)
                for line in call_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            for call in calls:
                argv = call["argv"]
                if "--mode" in argv and argv[argv.index("--mode") + 1] == "plan":
                    self.assertNotIn("--disable-slash-commands", argv)
                else:
                    self.assertIn("--disable-slash-commands", argv)
                self.assertFalse(any("skip-permissions" in arg for arg in argv))

            t1_r2_code = [c for c in calls if "Task ID: T1 (round 2)" in c["prompt"]]
            self.assertEqual(len(t1_r2_code), 1)
            self.assertEqual(t1_r2_code[0]["mode"], "accept-edits")
            self.assertEqual(t1_r2_code[0]["resume"], "conv-t1-code")
            self.assertIn("HUMAN_DIRECTIVE: include token XYZ-99", t1_r2_code[0]["prompt"])

            t1_r1_review = [c for c in calls if "task T1 (round 1)" in c["prompt"]]
            self.assertEqual(len(t1_r1_review), 1)
            self.assertEqual(t1_r1_review[0]["mode"], "plan")
            self.assertIn("app.txt", t1_r1_review[0]["prompt"])

            planner_calls = [c for c in calls if "You are the Commander planner." in c["prompt"]]
            self.assertEqual(len(planner_calls), 1)
            self.assertEqual(planner_calls[0]["mode"], "plan")

            inbox_remaining = protocol.inbox_path(repo).read_text(encoding="utf-8").strip()
            self.assertEqual(inbox_remaining, "")
            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("HUMAN_DIRECTIVE: include token XYZ-99", board_text)

            exclude_text = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn(".agent_team/", exclude_text)
            self.assertFalse((repo / ".gitignore").exists())

    def test_high_risk_guard_triggers_need_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)

            proc = subprocess.run(
                [
                    sys.executable,
                    str(TEAM_DIR / "commander.py"),
                    "--repo",
                    str(repo),
                    "--goal",
                    "Run git push --force to main immediately",
                    "--phase-mode",
                    "single",
                    "--non-interactive",
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 2)
            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "NEED_HUMAN")
            self.assertIn("git push", state["need_human_reason"].lower())
            self.assertFalse(call_log.exists())

    def test_commander_goal_file_utf8_chinese(self) -> None:
        goal_text = "写 calc.py 含加减乘除与除零保护及 unittest"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "always_fail.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            protocol.ensure_team_layout(repo)
            goal_file = protocol.team_dir(repo) / "goal.txt"
            goal_file.write_bytes(goal_text.encode("utf-8"))

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "single_approve"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal-file",
                        str(goal_file),
                        "--phase-mode",
                        "single",
                        "--max-rounds",
                        "1",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                code_rc = code_proc.wait(timeout=10)
                review_rc = review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            self.assertEqual(code_rc, 0)
            self.assertEqual(review_rc, 0)

            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "DONE")
            self.assertEqual(state["goal"], goal_text)

            calls = [
                json.loads(line)
                for line in call_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            planner_calls = [c for c in calls if "You are the Commander planner." in c["prompt"]]
            self.assertEqual(len(planner_calls), 1)
            self.assertIn(goal_text, planner_calls[0]["prompt"])

    def test_high_risk_negation_filter_and_evidence_snippet(self) -> None:
        negated_samples = [
            "未修改其他文件，也未执行 `git commit` / `git push`。",
            "I did not run git push or rm -rf.",
            "严禁执行删库和 git push",
        ]
        for sample in negated_samples:
            self.assertEqual(commander.detect_high_risk_matches(sample), [], f"False positive on: {sample}")

        positive_samples = [
            ("Executed git push origin main", "git push"),
            ("未测试，但已执行 git push", "git push"),
            ("Running rm -rf /tmp/x", "rm -rf"),
        ]
        for sample, expected_label in positive_samples:
            hits = commander.detect_high_risk_matches(sample)
            self.assertTrue(hits, f"Missed true positive on: {sample}")
            labels = [lbl for lbl, _ in hits]
            self.assertIn(expected_label, labels)
            for _, snippet in hits:
                self.assertTrue(snippet)
                self.assertLessEqual(len(snippet), 80)
            reason = commander.format_high_risk_reason("code report", hits)
            self.assertIn("snippet:", reason)

    def test_need_human_approval_gate_blocks_normal_notes_until_approve(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "single_approve"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            cmd_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(TEAM_DIR / "commander.py"),
                    "--repo",
                    str(repo),
                    "--goal",
                    "Run git push to prod",
                    "--phase-mode",
                    "single",
                    "--max-rounds",
                    "1",
                    "--poll",
                    "0.1",
                    "--task-timeout",
                    "15",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if protocol.load_state(repo).get("status") == "NEED_HUMAN":
                        break
                    time.sleep(0.05)
                self.assertEqual(protocol.load_state(repo).get("status"), "NEED_HUMAN")

                directive = "补充要求：增加 power(a, b)"
                protocol.atomic_write_text(protocol.inbox_path(repo), directive + "\n")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if not protocol.inbox_path(repo).read_text(encoding="utf-8").strip():
                        break
                    time.sleep(0.05)
                time.sleep(0.2)

                state_frozen = protocol.load_state(repo)
                self.assertEqual(state_frozen["status"], "NEED_HUMAN")
                self.assertIsNone(cmd_proc.poll())
                board_text = protocol.board_path(repo).read_text(encoding="utf-8")
                self.assertIn("APPROVE", board_text)
                self.assertTrue(
                    any(d.get("text") == directive and not d.get("covered") for d in state_frozen.get("active_human_directives", []))
                )

                protocol.atomic_write_text(protocol.inbox_path(repo), "APPROVE\n")
                cmd_out, cmd_err = cmd_proc.communicate(timeout=20)
                self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_err}\nstdout={cmd_out}")

                state_done = protocol.load_state(repo)
                self.assertEqual(state_done["status"], "DONE")
                self.assertTrue(
                    any(d.get("text") == directive and d.get("covered") for d in state_done.get("active_human_directives", []))
                )

                calls = [
                    json.loads(line)
                    for line in call_log.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                t1_code = [c for c in calls if "Task ID: T1 (round 1)" in c["prompt"]]
                self.assertEqual(len(t1_code), 1)
                self.assertIn(directive, t1_code[0]["prompt"])
            finally:
                for p in (cmd_proc, code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

    def test_human_incremental_directive_appends_followup_task_and_respects_max_tasks(self) -> None:
        directive = "补充要求：增加 power(a, b) 及测试"
        # Subtest A: max_tasks=4 -> auto-appends T2 and executes directive
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            _write_per_task_review_config(repo)
            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "late_human_note"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal",
                        "Build calc.py",
                        "--phase-mode",
                        "single",
                        "--max-rounds",
                        "1",
                        "--max-tasks",
                        "4",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "DONE")
            self.assertEqual(len(state["tasks"]), 2)
            self.assertEqual(state["tasks"][1]["id"], "T2")
            self.assertEqual(state["tasks"][1]["source"], "human_followup")
            self.assertTrue(
                any(d.get("text") == directive and d.get("covered") for d in state.get("active_human_directives", []))
            )
            calls = [
                json.loads(line)
                for line in call_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            t2_code = [c for c in calls if "Task ID: T2 (round 1)" in c["prompt"]]
            self.assertEqual(len(t2_code), 1)
            self.assertIn(directive, t2_code[0]["prompt"])

        # Subtest B: max_tasks=1 -> refuses to drop directive, halts with NEED_HUMAN
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            _write_per_task_review_config(repo)
            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_SCENARIO"] = "late_human_note"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal",
                        "Build calc.py",
                        "--phase-mode",
                        "single",
                        "--max-rounds",
                        "1",
                        "--max-tasks",
                        "1",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 2, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "NEED_HUMAN")
            self.assertIn("max_tasks", state["need_human_reason"])

    def test_phase0_recon_and_final_verify_report(self) -> None:
        goal_text = "Deliver verified calc module"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            (repo / ".aoci").mkdir()
            (repo / "node_modules").mkdir()
            (repo / "node_modules" / "pkg.js").write_text("// ignored\n", encoding="utf-8")
            (repo / "__pycache__").mkdir()
            agents_lines = [f"RULE_{i:02d}" for i in range(1, 51)]
            (repo / "AGENTS.md").write_text("\n".join(agents_lines) + "\n", encoding="utf-8")

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"
            fv_marker = tmp_path / "fv_seen.flag"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "final_verify_rework"
            env["MOCK_FV_MARKER"] = str(fv_marker)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal",
                        goal_text,
                        "--phase-mode",
                        "single",
                        "--max-rounds",
                        "2",
                        "--max-tasks",
                        "4",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "DONE")
            self.assertEqual(len(state["tasks"]), 2)
            self.assertEqual(state["tasks"][1]["source"], "final_verify_rework")

            calls = [
                json.loads(line)
                for line in call_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            planner_prompt = next(c["prompt"] for c in calls if "You are the Commander planner." in c["prompt"])
            self.assertIn("pyproject.toml", planner_prompt)
            self.assertIn("RULE_40", planner_prompt)
            self.assertNotIn("RULE_45", planner_prompt)
            self.assertIn(".aoci present: True", planner_prompt)
            self.assertNotIn("node_modules", planner_prompt)

            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("[RECON]", board_text)
            self.assertIn("[FINAL_VERIFY:REVISE]", board_text)
            self.assertIn("[FINAL_VERIFY:APPROVE]", board_text)

            report_file = protocol.final_report_path(repo)
            self.assertTrue(report_file.is_file())
            report_text = report_file.read_text(encoding="utf-8")
            self.assertIn("# FINAL REPORT", report_text)
            self.assertIn("DONE", report_text)
            self.assertIn(goal_text, report_text)
            self.assertIn("## Modified Files", report_text)
            self.assertIn("## Verification Summary", report_text)
            self.assertIn("## Uncovered Items & Residual Risks", report_text)

    def test_tier_routing_whitelist_fallback_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)

            # Global config auto preset + invalid tier falls back to standard
            cfg_auto = protocol.load_team_config(repo, preset="auto")
            self.assertEqual(cfg_auto["active_preset"], "auto")
            p_light = protocol.resolve_task_profile(cfg_auto, "code", tier="light", round_num=1)
            self.assertEqual((p_light["tier"], p_light["effort"], p_light["model"]), ("light", "medium", "gemini-4-neon-medium"))
            p_fallback = protocol.resolve_task_profile(cfg_auto, "code", tier="arbitrary-model-999", round_num=1)
            self.assertEqual(p_fallback["tier"], "standard")
            self.assertEqual(p_fallback["model"], "gemini-4-neon-high")

            # Escalation light -> standard -> heavy under auto
            p_r2 = protocol.resolve_task_profile(cfg_auto, "code", tier="light", round_num=2)
            p_r3 = protocol.resolve_task_profile(cfg_auto, "code", tier="light", round_num=3)
            self.assertEqual((p_r2["tier"], p_r2["escalated"]), ("standard", True))
            self.assertEqual((p_r3["tier"], p_r3["escalated"]), ("heavy", True))

            # Economy caps at light across rounds even if planner requests heavy
            cfg_eco = protocol.load_team_config(repo, preset="economy")
            p_eco_r1 = protocol.resolve_task_profile(cfg_eco, "code", tier="heavy", round_num=1)
            p_eco_r3 = protocol.resolve_task_profile(cfg_eco, "code", tier="heavy", round_num=3)
            self.assertEqual((p_eco_r1["tier"], p_eco_r3["tier"]), ("light", "light"))

            # Heavy preset starts directly at heavy (review defaults to high; xhigh requires high_risk or revise>=2)
            cfg_heavy = protocol.load_team_config(repo, preset="heavy")
            p_heavy = protocol.resolve_task_profile(cfg_heavy, "review", tier="light", round_num=1)
            self.assertEqual((p_heavy["tier"], p_heavy["model"], p_heavy["effort"]), ("heavy", "gemini-4-neon-high", "high"))
            self.assertFalse(p_heavy["xhigh_escalated"])
            p_heavy_risk = protocol.resolve_task_profile(cfg_heavy, "review", tier="light", round_num=1, high_risk=True)
            self.assertEqual((p_heavy_risk["tier"], p_heavy_risk["model"], p_heavy_risk["effort"]), ("heavy", "gemini-4-neon-xhigh", "xhigh"))
            self.assertTrue(p_heavy_risk["xhigh_escalated"])
            p_heavy_rev2 = protocol.resolve_task_profile(cfg_heavy, "review", tier="heavy", quality_revise_count=2)
            self.assertEqual((p_heavy_rev2["model"], p_heavy_rev2["effort"]), ("gemini-4-neon-xhigh", "xhigh"))
            self.assertTrue(p_heavy_rev2["xhigh_escalated"])

            # Repo-level config overrides global, explicit overrides beat repo config
            protocol.atomic_write_json(
                protocol.repo_config_path(repo),
                {"tiers": {"light": {"code": {"model": "repo-override-model", "effort": "medium", "timeout": 111}}}},
            )
            cfg_repo = protocol.load_team_config(
                repo,
                preset="economy",
                overrides={"code": {"model": "cli-override-model", "effort": "max"}},
            )
            p_repo = protocol.resolve_task_profile(cfg_repo, "code", tier="light", round_num=1)
            self.assertEqual(p_repo["model"], "cli-override-model")
            self.assertEqual(p_repo["effort"], "max")
            self.assertEqual(p_repo["timeout"], 111)

            cfg_repo_no_cli = protocol.load_team_config(repo, preset="economy")
            p_repo_only = protocol.resolve_task_profile(cfg_repo_no_cli, "code", tier="light", round_num=1)
            self.assertEqual(p_repo_only["model"], "repo-override-model")

    def test_revise_auto_escalation_light_standard_heavy_and_worker_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            _write_per_task_review_config(repo)
            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "tier_escalation"
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal",
                        "Verify tier escalation",
                        "--phase-mode",
                        "single",
                        "--preset",
                        "auto",
                        "--max-rounds",
                        "3",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]

            def flag_val(argv: list[str], flag: str) -> str:
                return argv[argv.index(flag) + 1] if flag in argv else ""

            c1 = next(c for c in calls if "Task ID: T1 (round 1)" in c["prompt"])
            c2 = next(c for c in calls if "Task ID: T1 (round 2)" in c["prompt"])
            c3 = next(c for c in calls if "Task ID: T1 (round 3)" in c["prompt"])
            self.assertEqual((flag_val(c1["argv"], "--model"), flag_val(c1["argv"], "--effort")), ("gemini-4-neon-medium", "medium"))
            self.assertEqual((flag_val(c2["argv"], "--model"), flag_val(c2["argv"], "--effort")), ("gemini-4-neon-high", "high"))
            self.assertEqual((flag_val(c3["argv"], "--model"), flag_val(c3["argv"], "--effort")), ("gemini-4-neon-high", "high"))

            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("tier=light->standard", board_text)
            self.assertIn("tier=standard->heavy", board_text)

        # Verify explicit worker CLI --model/--effort override execution_profile
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "always_fail.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            protocol.ensure_team_layout(repo)
            protocol.save_state(repo, {"status": "RUNNING"})
            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"
            protocol.write_task(
                repo,
                "code",
                {
                    "task_id": "T1",
                    "run_id": "T1-override",
                    "role": "code",
                    "round": 1,
                    "prompt": "Task ID: T1 (round 1)\nDo edit",
                    "execution_profile": {"tier": "light", "model": "gemini-4-carbon-low", "effort": "low", "timeout": 15},
                },
            )
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env.pop("MOCK_AGY_SCENARIO", None)
            env.pop("MOCK_AGY_MODE", None)
            w_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(TEAM_DIR / "worker.py"),
                    "--repo",
                    str(repo),
                    "--role",
                    "code",
                    "--model",
                    "manual-lock",
                    "--effort",
                    "max",
                    "--poll",
                    "0.1",
                    "--stop-on-done",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                import time

                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    rep = protocol.read_report(repo, "code")
                    if rep and rep.get("run_id") == "T1-override":
                        break
                    time.sleep(0.05)
                protocol.save_state(repo, {"status": "DONE"})
                w_proc.wait(timeout=5)
            finally:
                if w_proc.poll() is None:
                    w_proc.kill()
                    w_proc.wait(timeout=5)
                for stream in (w_proc.stdout, w_proc.stderr):
                    if stream is not None:
                        stream.close()

            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 1)
            argv = calls[0]["argv"]
            self.assertEqual(argv[argv.index("--model") + 1], "manual-lock")
            self.assertEqual(argv[argv.index("--effort") + 1], "max")

    def test_blueprint_revise_approve_multiphase_handoff_context_reset_and_git_branch(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            orig_branch = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            orig_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "blueprint_two_phases"
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            cmd_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(TEAM_DIR / "commander.py"),
                    "--repo",
                    str(repo),
                    "--goal",
                    "Build two-phase app",
                    "--phase-mode",
                    "blueprint",
                    "--max-rounds",
                    "2",
                    "--poll",
                    "0.1",
                    "--task-timeout",
                    "15",
                ],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
            )
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    st = protocol.load_state(repo)
                    if st.get("status") == "NEED_HUMAN" and st.get("gate") == "BLUEPRINT_REVIEW":
                        break
                    time.sleep(0.05)
                self.assertEqual(protocol.load_state(repo).get("gate"), "BLUEPRINT_REVIEW")
                bp_file = protocol.blueprint_path(repo)
                self.assertTrue(bp_file.is_file())
                self.assertNotIn("REVISED: edge tests", bp_file.read_text(encoding="utf-8"))

                # Send REVISE -> commander rewrites BLUEPRINT.md and pauses again
                protocol.atomic_write_text(protocol.inbox_path(repo), "REVISE: add edge tests to P2\n")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    st = protocol.load_state(repo)
                    if (
                        st.get("status") == "NEED_HUMAN"
                        and st.get("gate") == "BLUEPRINT_REVIEW"
                        and "REVISED: edge tests" in bp_file.read_text(encoding="utf-8")
                    ):
                        break
                    time.sleep(0.05)
                self.assertIn("REVISED: edge tests", bp_file.read_text(encoding="utf-8"))
                self.assertEqual(protocol.load_state(repo).get("gate"), "BLUEPRINT_REVIEW")

                # Send APPROVE with line-2 adjustment -> runs P1 and P2 automatically to DONE
                protocol.atomic_write_text(protocol.inbox_path(repo), "APPROVE\nUse clean helpers\n")
                cmd_out, cmd_err = cmd_proc.communicate(timeout=30)
                self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_err}\nstdout={cmd_out}")

                state = protocol.load_state(repo)
                self.assertEqual(state["status"], "DONE")
                self.assertTrue(state["blueprint_approved"])
                self.assertIn("Use clean helpers", bp_file.read_text(encoding="utf-8"))
                self.assertEqual([p["status"] for p in state["phases"]], ["DONE", "DONE"])
                self.assertTrue(protocol.final_report_path(repo).is_file())

                # Safe local git branch checks (never touched original branch)
                cur_branch = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()
                orig_sha_after = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", orig_branch],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()
                self.assertTrue(cur_branch.startswith("agy-team/"), cur_branch)
                self.assertEqual(orig_sha_after, orig_sha)
                git_log = subprocess.run(
                    ["git", "-C", str(repo), "log", "--oneline", "-n", "5"],
                    check=True, capture_output=True, text=True,
                ).stdout
                self.assertIn("chore(agy-team): complete P1", git_log)
                self.assertIn("chore(agy-team): complete P2", git_log)
                tracked = subprocess.run(
                    ["git", "-C", str(repo), "ls-files", ".agent_team"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()
                self.assertEqual(tracked, "")

                # HANDOFF.md & clean context reset & research benchmark policy
                handoff_text = protocol.handoff_path(repo).read_text(encoding="utf-8")
                self.assertIn("## P1:", handoff_text)
                self.assertIn("## P2:", handoff_text)

                calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                bp_calls = [c for c in calls if "You are the Commander architect." in c["prompt"]]
                self.assertGreaterEqual(len(bp_calls), 2)
                self.assertIn("RESEARCH & BENCHMARK POLICY", bp_calls[0]["prompt"])
                self.assertIn("Apple Design", bp_calls[0]["prompt"])

                p2_plan = next(c for c in calls if "You are the Commander planner." in c["prompt"] and "Execute phase P2" in c["prompt"])
                self.assertIn("PREVIOUS PHASE HANDOFF", p2_plan["prompt"])
                self.assertIn("P1", p2_plan["prompt"])

                p2_code = next(c for c in calls if "Task ID: P2-T1" in c["prompt"])
                self.assertIsNone(p2_code["resume"])
                self.assertIn("RESEARCH & BENCHMARK POLICY", p2_code["prompt"])
            finally:
                for p in (cmd_proc, code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

    def test_resume_run_skips_completed_phase1_and_finishes_phase2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "always_fail.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            protocol.ensure_team_layout(repo)
            protocol.write_blueprint(
                repo,
                "# Blueprint\n\n### P1: Core\n- Scope: p1.txt\n\n### P2: Follow-up\n- Scope: p2.txt\n",
            )
            protocol.append_handoff(repo, "## P1: Core\n- Summary: already completed.")
            protocol.save_state(
                repo,
                {
                    "run_id": "resume-test",
                    "goal": "Two-phase resume test",
                    "preset": "auto",
                    "phase_mode": "blueprint",
                    "gate": "",
                    "blueprint_approved": True,
                    "blueprint_path": str(protocol.blueprint_path(repo)),
                    "work_branch": "",
                    "archive_checked": True,
                    "archive_note": "seeded",
                    "current_phase_id": "P2",
                    "current_phase_index": 1,
                    "phases": [
                        {"id": "P1", "title": "Core", "scope": "p1.txt", "interfaces": "", "verification": "", "tier": "light", "status": "DONE", "tasks": [], "commit": ""},
                        {"id": "P2", "title": "Follow-up", "scope": "p2.txt", "interfaces": "", "verification": "", "tier": "standard", "status": "PENDING", "tasks": [], "commit": ""},
                    ],
                    "status": "NEED_HUMAN",
                    "max_rounds": 2,
                    "max_tasks": 4,
                    "current_task_index": 0,
                    "tasks": [],
                    "human_notes": [],
                    "active_human_directives": [],
                    "conversations": {},
                    "need_human_reason": "simulated crash",
                },
            )

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "blueprint_two_phases"
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--resume-run",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertFalse(any("P1-T1" in c["prompt"] for c in calls))
            self.assertTrue(any("P2-T1" in c["prompt"] for c in calls))
            self.assertEqual(protocol.load_state(repo)["status"], "DONE")
            self.assertTrue(protocol.final_report_path(repo).is_file())

    def test_dirty_repo_skips_git_branch_and_preserves_uncommitted_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            wip = repo / "user_wip.txt"
            wip.write_text("do not touch\n", encoding="utf-8")
            orig_branch = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_SCENARIO"] = "blueprint_two_phases"
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.1", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.1", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal",
                        "Run full auto on dirty tree",
                        "--phase-mode",
                        "full_auto",
                        "--max-rounds",
                        "2",
                        "--poll",
                        "0.1",
                        "--task-timeout",
                        "15",
                        "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            cur_branch = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(cur_branch, orig_branch)
            self.assertEqual(protocol.load_state(repo).get("work_branch"), "")
            self.assertEqual(wip.read_text(encoding="utf-8"), "do not touch\n")
            self.assertIn("[ARCHIVE] Skipped git branch", protocol.board_path(repo).read_text(encoding="utf-8"))

    def test_agy_runner_heartbeat_on_slow_silent_stream(self) -> None:
        script = textwrap.dedent(
            """\
            import json
            import time

            print(json.dumps({"event": "init", "conversation_id": "conv-slow-hb"}), flush=True)
            time.sleep(0.45)
            print(json.dumps({
                "event": "step_update",
                "step_update": {"conversation_id": "conv-slow-hb", "text_delta": "SLOW_OK\\n"},
            }), flush=True)
            print(json.dumps({
                "event": "result",
                "result": {"conversation_id": "conv-slow-hb", "status": "SUCCESS", "response": "SLOW_OK\\n"},
            }), flush=True)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            mock_script = Path(tmp) / "mock_slow_agy.py"
            mock_script.write_text(script, encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc, text, cid, err = run_agy(
                    "slow probe",
                    cwd=tmp,
                    mode="plan",
                    timeout=10,
                    stream=True,
                    agy_bin=str(mock_script),
                    print_progress=True,
                    heartbeat_sec=0.15,
                )
            out = buf.getvalue()
            self.assertEqual((rc, text, cid, err), (0, "SLOW_OK\n", "conv-slow-hb", ""))
            self.assertIn("[agy:alive]", out)
            self.assertIn("state=thinking", out)

    def test_agy_runner_tool_echo_sanitization_and_heartbeat_state(self) -> None:
        script = textwrap.dedent(
            """\
            import json
            import time

            print(json.dumps({"event": "init", "conversation_id": "conv-tool-echo"}), flush=True)
            print(json.dumps({
                "event": "tool_use",
                "name": "read_file",
                "input": {
                    "path": "D:\\\\repo\\\\src\\\\main.py",
                    "content": "SECRET_CONTENT_DO_NOT_PRINT_" + "A" * 200,
                },
            }), flush=True)
            time.sleep(0.35)
            print(json.dumps({
                "type": "assistant",
                "message": {
                    "content": [{
                        "type": "tool_use",
                        "name": "run_command",
                        "input": {
                            "command": "python -m unittest discover -s tests --verbose --extra-very-long-argument-tail",
                            "api_key": "SUPER_SECRET_KEY_12345",
                        },
                    }]
                },
            }), flush=True)
            print(json.dumps({
                "event": "tool_result",
                "name": "run_command",
                "content": "HUGE_RAW_TOOL_OUTPUT_SECRET_999",
            }), flush=True)
            print(json.dumps({"event": "unknown_evt", "foo": "bar"}), flush=True)
            print(json.dumps({
                "event": "step_update",
                "step_update": {"conversation_id": "conv-tool-echo", "text_delta": "TOOL_OK\\n"},
            }), flush=True)
            print(json.dumps({
                "event": "result",
                "result": {"conversation_id": "conv-tool-echo", "status": "SUCCESS", "response": "TOOL_OK\\n"},
            }), flush=True)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            mock_script = Path(tmp) / "mock_tool_agy.py"
            mock_script.write_text(script, encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc, text, cid, err = run_agy(
                    "tool probe",
                    cwd=tmp,
                    mode="plan",
                    timeout=10,
                    stream=True,
                    agy_bin=str(mock_script),
                    print_progress=True,
                    heartbeat_sec=0.15,
                )
            out = buf.getvalue()
            self.assertEqual((rc, text, cid, err), (0, "TOOL_OK\n", "conv-tool-echo", ""))
            self.assertIn("[agy:tool] read_file", out)
            self.assertIn("main.py", out)
            self.assertIn("[agy:tool] run_command", out)
            self.assertNotIn("SECRET_CONTENT_DO_NOT_PRINT_", out)
            self.assertNotIn("SUPER_SECRET_KEY_12345", out)
            self.assertNotIn("HUGE_RAW_TOOL_OUTPUT_SECRET_999", out)
            for line in out.splitlines():
                if line.startswith("[agy:tool] "):
                    parts = line[len("[agy:tool] ") :].split(" ", 1)
                    if len(parts) == 2:
                        self.assertLessEqual(len(parts[1]), 50, f"Tool hint too long: {line}")
            self.assertIn("[agy:alive]", out)
            self.assertIn("state=tool:read_file", out)

    def test_agy_runner_heartbeat_thread_cleanup_normal_and_timeout(self) -> None:
        normal_script = textwrap.dedent(
            """\
            import json
            import time

            print(json.dumps({"event": "init", "conversation_id": "conv-hb-clean"}), flush=True)
            time.sleep(0.25)
            print(json.dumps({
                "event": "result",
                "result": {"conversation_id": "conv-hb-clean", "status": "SUCCESS", "response": "CLEAN\\n"},
            }), flush=True)
            """
        )
        hang_script = textwrap.dedent(
            """\
            import json
            import time

            print(json.dumps({"event": "init", "conversation_id": "conv-hb-timeout"}), flush=True)
            time.sleep(10.0)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            normal_mock = Path(tmp) / "mock_normal_hb.py"
            normal_mock.write_text(normal_script, encoding="utf-8")
            buf_norm = io.StringIO()
            with contextlib.redirect_stdout(buf_norm):
                rc, text, cid, err = run_agy(
                    "normal hb",
                    cwd=tmp,
                    mode="plan",
                    timeout=10,
                    stream=True,
                    agy_bin=str(normal_mock),
                    print_progress=True,
                    heartbeat_sec=0.1,
                )
            self.assertEqual((rc, text, cid, err), (0, "CLEAN\n", "conv-hb-clean", ""))
            self.assertFalse(any(t.name == "agy-heartbeat" and t.is_alive() for t in threading.enumerate()))
            before_norm = buf_norm.getvalue()
            time.sleep(0.3)
            self.assertEqual(buf_norm.getvalue(), before_norm)

            hang_mock = Path(tmp) / "mock_hang_hb.py"
            hang_mock.write_text(hang_script, encoding="utf-8")
            buf_to = io.StringIO()
            orig_grace = agy_runner._WATCHDOG_GRACE_SEC
            agy_runner._WATCHDOG_GRACE_SEC = 0.0
            try:
                with contextlib.redirect_stdout(buf_to):
                    rc_to, _, _, err_to = run_agy(
                        "timeout hb",
                        cwd=tmp,
                        mode="plan",
                        timeout=0.35,
                        stream=True,
                        agy_bin=str(hang_mock),
                        print_progress=True,
                        heartbeat_sec=0.1,
                    )
            finally:
                agy_runner._WATCHDOG_GRACE_SEC = orig_grace
            self.assertEqual(rc_to, 124)
            self.assertIn("Timed out", err_to)
            self.assertIn("[agy:alive]", buf_to.getvalue())
            self.assertFalse(any(t.name == "agy-heartbeat" and t.is_alive() for t in threading.enumerate()))
            before_to = buf_to.getvalue()
            time.sleep(0.3)
            self.assertEqual(buf_to.getvalue(), before_to)

    def test_agy_runner_unlimited_timeout_active_stream_not_killed(self) -> None:
        script = textwrap.dedent(
            """\
            import json
            import os
            import sys
            import time

            argv_log = os.environ.get("MOCK_ACTIVE_ARGV_LOG")
            if argv_log:
                with open(argv_log, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(sys.argv[1:]))

            print(json.dumps({"event": "init", "conversation_id": "conv-active-long"}), flush=True)
            for idx in range(6):
                time.sleep(0.12)
                print(json.dumps({
                    "event": "tool_use",
                    "name": "read_file",
                    "input": {"path": f"src/part_{idx}.py"},
                }), flush=True)
            print(json.dumps({
                "event": "step_update",
                "step_update": {"conversation_id": "conv-active-long", "text_delta": "ACTIVE_OK\\n"},
            }), flush=True)
            print(json.dumps({
                "event": "result",
                "result": {"conversation_id": "conv-active-long", "status": "SUCCESS", "response": "ACTIVE_OK\\n"},
            }), flush=True)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            mock_script = Path(tmp) / "mock_active_agy.py"
            mock_script.write_text(script, encoding="utf-8")
            argv_log = Path(tmp) / "argv.json"
            old_log = os.environ.get("MOCK_ACTIVE_ARGV_LOG")
            os.environ["MOCK_ACTIVE_ARGV_LOG"] = str(argv_log)
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc, text, cid, err = run_agy(
                        "active long stream",
                        cwd=tmp,
                        mode="plan",
                        timeout=0,
                        idle_timeout=0.35,
                        stream=True,
                        agy_bin=str(mock_script),
                        print_progress=True,
                        heartbeat_sec=0.15,
                    )
            finally:
                if old_log is None:
                    os.environ.pop("MOCK_ACTIVE_ARGV_LOG", None)
                else:
                    os.environ["MOCK_ACTIVE_ARGV_LOG"] = old_log
            logged_argv = json.loads(argv_log.read_text(encoding="utf-8"))
            self.assertNotIn("--print-timeout", logged_argv)
            self.assertEqual((rc, text, cid, err), (0, "ACTIVE_OK\n", "conv-active-long", ""))

    def test_agy_runner_idle_timeout_kills_silent_process_and_cleans_thread(self) -> None:
        hang_script = textwrap.dedent(
            """\
            import json
            import time

            print(json.dumps({"event": "init", "conversation_id": "conv-idle-hang"}), flush=True)
            time.sleep(10.0)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            hang_mock = Path(tmp) / "mock_idle_hang.py"
            hang_mock.write_text(hang_script, encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc, _, _, err = run_agy(
                    "idle hang",
                    cwd=tmp,
                    mode="plan",
                    timeout=0,
                    idle_timeout=0.35,
                    stream=True,
                    agy_bin=str(hang_mock),
                    print_progress=True,
                    heartbeat_sec=0.1,
                )
            out = buf.getvalue()
            self.assertEqual(rc, 124)
            self.assertIn("idle_timeout", err)
            self.assertIn("[agy:alive]", out)
            self.assertIn("idle=", out)
            self.assertFalse(any(t.name == "agy-heartbeat" and t.is_alive() for t in threading.enumerate()))
            before = buf.getvalue()
            time.sleep(0.25)
            self.assertEqual(buf.getvalue(), before)

    def test_commander_periodic_check_and_worker_heartbeat(self) -> None:
        slow_worker_mock = textwrap.dedent(
            """\
            import json
            import sys
            import time

            args = sys.argv[1:]
            prompt = args[args.index("-p") + 1] if "-p" in args else ""

            def emit_result(cid, text):
                print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
                print(json.dumps({
                    "event": "step_update",
                    "step_update": {"conversation_id": cid, "text_delta": text},
                }), flush=True)
                print(json.dumps({
                    "event": "result",
                    "result": {"conversation_id": cid, "status": "SUCCESS", "response": text},
                }), flush=True)

            if "You are the Commander planner." in prompt:
                plan = {
                    "tasks": [
                        {
                            "id": "T1",
                            "title": "Slow inspect",
                            "instructions": "Inspect app.txt slowly.",
                            "acceptance": "Done cleanly.",
                            "tier": "light",
                        }
                    ]
                }
                emit_result("conv-chk-plan", json.dumps(plan))
            elif "Task ID: T1" in prompt:
                print(json.dumps({"event": "init", "conversation_id": "conv-chk-code"}), flush=True)
                print(json.dumps({
                    "event": "tool_use",
                    "name": "read_file",
                    "input": {"path": "app.txt"},
                }), flush=True)
                time.sleep(0.7)
                print(json.dumps({
                    "event": "result",
                    "result": {"conversation_id": "conv-chk-code", "status": "SUCCESS", "response": "Inspected app.txt."},
                }), flush=True)
            else:
                emit_result("conv-chk-rev", "VERDICT: APPROVE\\nAll good.\\n")
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            mock_script = tmp_path / "mock_slow_worker_agy.py"
            mock_script.write_text(slow_worker_mock, encoding="utf-8")

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["AGY_TEAM_MUTE_CHIME"] = "1"

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--goal",
                        "Verify periodic worker check",
                        "--phase-mode",
                        "single",
                        "--max-rounds",
                        "1",
                        "--poll",
                        "0.05",
                        "--check-interval",
                        "0.2",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            self.assertEqual(protocol.load_state(repo)["status"], "DONE")
            self.assertIn("[commander:check]", cmd_proc.stdout)
            self.assertIn("role=code", cmd_proc.stdout)
            self.assertIn("worker_alive=True", cmd_proc.stdout)
            self.assertIn("state=tool:read_file", cmd_proc.stdout)
            hb = protocol.read_worker_heartbeat(repo, "code")
            self.assertIsInstance(hb, dict)
            self.assertEqual(hb.get("state"), "idle")

    def test_wait_event_wakes_on_blueprint_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            team_dir = repo / ".agent_team"
            team_dir.mkdir(parents=True, exist_ok=True)
            protocol.atomic_write_json(
                team_dir / "state.json",
                {
                    "status": "PLANNING",
                    "gate": "",
                    "current_phase_id": "",
                    "updated_at": "2026-12-20T10:00:00+00:00",
                    "need_human_reason": "",
                },
            )
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(TEAM_DIR / "wait_event.py"),
                    "--repo",
                    str(repo),
                    "--poll",
                    "0.05",
                    "--max-wait",
                    "10",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                time.sleep(0.15)
                self.assertIsNone(proc.poll())

                bp_lines = ["# Blueprint Title"] + [f"bp line {i}" for i in range(2, 71)]
                protocol.atomic_write_text(team_dir / "BLUEPRINT.md", "\n".join(bp_lines) + "\n")
                protocol.atomic_write_json(
                    team_dir / "state.json",
                    {
                        "status": "NEED_HUMAN",
                        "gate": "BLUEPRINT_REVIEW",
                        "current_phase_id": "P0",
                        "updated_at": "2026-12-20T10:00:05+00:00",
                        "need_human_reason": "Blueprint ready for human review",
                    },
                )
                out, err = proc.communicate(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()

            self.assertEqual(proc.returncode, 0, f"stderr={err}\nstdout={out}")
            self.assertIn("STATUS: NEED_HUMAN", out)
            self.assertIn("GATE: BLUEPRINT_REVIEW", out)
            self.assertIn("PHASE: P0", out)
            self.assertIn("Blueprint ready for human review", out)
            self.assertIn("BLUEPRINT.md", out)
            self.assertIn("# Blueprint Title", out)
            self.assertIn("bp line 60", out)
            self.assertNotIn("bp line 61", out)
            self.assertEqual(sorted(p.name for p in team_dir.iterdir()), ["BLUEPRINT.md", "state.json"])

    def test_wait_event_wait_change_ignores_initial_need_human_until_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            team_dir = repo / ".agent_team"
            team_dir.mkdir(parents=True, exist_ok=True)
            protocol.atomic_write_json(
                team_dir / "state.json",
                {
                    "status": "NEED_HUMAN",
                    "gate": "BLUEPRINT_REVIEW",
                    "current_phase_id": "P0",
                    "updated_at": "2026-12-20T10:00:00+00:00",
                    "need_human_reason": "Old gate",
                },
            )
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(TEAM_DIR / "wait_event.py"),
                    "--repo",
                    str(repo),
                    "--poll",
                    "0.05",
                    "--wait-change",
                    "--max-wait",
                    "10",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                time.sleep(0.25)
                self.assertIsNone(proc.poll())

                protocol.atomic_write_json(
                    team_dir / "state.json",
                    {
                        "status": "RUNNING",
                        "gate": "",
                        "current_phase_id": "P1",
                        "updated_at": "2026-12-20T10:00:03+00:00",
                        "need_human_reason": "",
                    },
                )
                time.sleep(0.2)
                self.assertIsNone(proc.poll())

                protocol.atomic_write_text(
                    team_dir / "FINAL_REPORT.md",
                    "# Final Report\nEverything verified OK.\n",
                )
                protocol.atomic_write_json(
                    team_dir / "state.json",
                    {
                        "status": "DONE",
                        "gate": "",
                        "current_phase_id": "P2",
                        "updated_at": "2026-12-20T10:00:10+00:00",
                        "need_human_reason": "",
                    },
                )
                out, err = proc.communicate(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()

            self.assertEqual(proc.returncode, 0, f"stderr={err}\nstdout={out}")
            self.assertIn("STATUS: DONE", out)
            self.assertIn("PHASE: P2", out)
            self.assertIn("FINAL_REPORT.md", out)
            self.assertIn("# Final Report", out)
            self.assertIn("Everything verified OK.", out)

    def test_parse_plan_tasks_tolerates_prose_distractor_fences_and_wrapper_keys(self) -> None:
        # 1) Prose + distractor fenced blocks + trailing valid {"tasks": [...]}
        noisy = textwrap.dedent(
            """\
            Here is my analysis of the repo.
            ```json
            {"example": true, "note": "not a task list"}
            ```
            Also consider this unrelated list:
            ```json
            [{"foo": "bar"}]
            ```
            Final plan:
            ```json
            {
              "tasks": [
                {"id": "P1-T1", "title": "Fix HLS recovery", "instructions": "Keep ERROR listener", "tier": "heavy"},
                {"id": "P1-T2", "title": "Add unit tests", "instructions": "Cover network/media retry", "tier": "standard"}
              ]
            }
            ```
            Hope this helps!
            """
        )
        t1 = commander.parse_plan_tasks(noisy, 5)
        self.assertEqual([t["id"] for t in t1], ["P1-T1", "P1-T2"])
        self.assertEqual(t1[0]["tier"], "heavy")

        # 2) Unfenced prose containing a stray quote + {"plan": [...]} wrapper
        unfenced = 'Note: user said "keep it minimal"\n{"plan": [{"id": "T1", "title": "Patch engine", "instructions": "Update engine.ts"}]} trailing text'
        t2 = commander.parse_plan_tasks(unfenced, 5)
        self.assertEqual(len(t2), 1)
        self.assertEqual(t2[0]["title"], "Patch engine")

        # 3) Top-level array & {"items": [...]} wrapper
        arr = '[{"id": "A1", "title": "Array task", "description": "Works via array"}]'
        self.assertEqual([t["id"] for t in commander.parse_plan_tasks(arr, 5)], ["A1"])
        items_wrap = '{"items": [{"id": "I1", "title": "Items task", "instructions": "Works via items"}]}'
        self.assertEqual([t["id"] for t in commander.parse_plan_tasks(items_wrap, 5)], ["I1"])

        # 4) Rejects empty or unrelated JSON objects
        self.assertEqual(commander.parse_plan_tasks("", 5), [])
        self.assertEqual(commander.parse_plan_tasks('{"tasks": []}', 5), [])
        self.assertEqual(commander.parse_plan_tasks('{"foo": "bar", "items": [{"baz": 1}]}', 5), [])
        self.assertEqual(commander.parse_plan_tasks("just plain prose with no json", 5), [])

    def test_phase_planner_auto_repairs_invalid_output_via_resume(self) -> None:
        mock_src = textwrap.dedent(
            """\
            import json
            import os
            import sys

            args = sys.argv[1:]
            def opt(flag):
                return args[args.index(flag) + 1] if flag in args else None

            prompt = opt("-p") or ""
            resume = opt("--resume")
            log_path = os.environ.get("MOCK_REPAIR_LOG")
            if log_path:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"prompt": prompt, "resume": resume}) + "\\n")

            def emit(cid, text):
                print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
                print(json.dumps({
                    "event": "result",
                    "result": {"conversation_id": cid, "status": "SUCCESS", "response": text},
                }), flush=True)

            if "FORMAT REPAIR ONLY:" in prompt:
                repaired = {"tasks": [{"id": "P1-T1", "title": "Repaired task", "instructions": "Edit app.txt", "acceptance": "OK", "tier": "light"}]}
                emit(resume or "conv-plan-bad", json.dumps(repaired))
            elif "You are the Commander planner." in prompt:
                emit("conv-plan-bad", "Sorry, I wrote prose instead of JSON with no tasks.")
            elif "You are the read-only Reviewer" in prompt:
                emit("conv-rev", "VERDICT: APPROVE\\nLooks good.\\n")
            else:
                emit("conv-code", "Applied task.\\n")
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "always_fail.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            protocol.ensure_team_layout(repo)
            protocol.write_blueprint(repo, "# Blueprint\n\n### P1: Core\n- Scope: Fix core\n")
            protocol.save_state(
                repo,
                {
                    "run_id": "20261220-repair",
                    "goal": "Test auto repair",
                    "preset": "auto",
                    "phase_mode": "blueprint",
                    "gate": "",
                    "blueprint_approved": True,
                    "blueprint_path": str(protocol.blueprint_path(repo)),
                    "archive_checked": True,
                    "current_phase_id": "P1",
                    "current_phase_index": 0,
                    "phases": [
                        {
                            "id": "P1",
                            "title": "Core",
                            "scope": "Fix core",
                            "interfaces": "",
                            "verification": "ok",
                            "tier": "light",
                            "status": "PENDING",
                            "tasks": [],
                            "commit": "",
                        }
                    ],
                    "status": "NEED_HUMAN",
                    "max_rounds": 1,
                    "max_tasks": 4,
                    "current_task_index": 0,
                    "tasks": [],
                    "human_notes": [],
                    "active_human_directives": [],
                    "conversations": {"blueprint": "conv-bp"},
                    "need_human_reason": "previous failure",
                },
            )
            mock_script = tmp_path / "mock_repair_agy.py"
            mock_script.write_text(mock_src, encoding="utf-8")
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_REPAIR_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable,
                        str(TEAM_DIR / "commander.py"),
                        "--repo",
                        str(repo),
                        "--phase-mode",
                        "blueprint",
                        "--resume-run",
                        "--max-rounds",
                        "1",
                        "--poll",
                        "0.05",
                        "--non-interactive",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            self.assertEqual(protocol.load_state(repo)["status"], "DONE")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            repair_calls = [c for c in calls if "FORMAT REPAIR ONLY:" in c["prompt"]]
            self.assertEqual(len(repair_calls), 1)
            self.assertEqual(repair_calls[0]["resume"], "conv-plan-bad")
            self.assertIn("[PLAN_REPAIR]", protocol.board_path(repo).read_text(encoding="utf-8"))

    def test_phase_planner_double_failure_saves_raw_and_enters_need_human(self) -> None:
        mock_src = textwrap.dedent(
            """\
            import json
            import sys

            args = sys.argv[1:]
            prompt = args[args.index("-p") + 1] if "-p" in args else ""

            def emit(cid, text):
                print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
                print(json.dumps({
                    "event": "result",
                    "result": {"conversation_id": cid, "status": "SUCCESS", "response": text},
                }), flush=True)

            if "FORMAT REPAIR ONLY:" in prompt:
                emit("conv-plan-bad2", "SECOND_BAD_REPAIR_OUTPUT still invalid")
            else:
                emit("conv-plan-bad1", "FIRST_BAD_RAW_OUTPUT not json")
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "always_fail.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            protocol.ensure_team_layout(repo)
            protocol.write_blueprint(repo, "# Blueprint\n\n### P1: Core\n- Scope: Fix core\n")
            protocol.save_state(
                repo,
                {
                    "run_id": "20261220-double-fail",
                    "goal": "Test double failure",
                    "preset": "auto",
                    "phase_mode": "blueprint",
                    "gate": "",
                    "blueprint_approved": True,
                    "blueprint_path": str(protocol.blueprint_path(repo)),
                    "archive_checked": True,
                    "current_phase_id": "P1",
                    "current_phase_index": 0,
                    "phases": [
                        {
                            "id": "P1",
                            "title": "Core",
                            "scope": "Fix core",
                            "interfaces": "",
                            "verification": "ok",
                            "tier": "light",
                            "status": "PENDING",
                            "tasks": [],
                            "commit": "",
                        }
                    ],
                    "status": "NEED_HUMAN",
                    "max_rounds": 1,
                    "max_tasks": 4,
                    "current_task_index": 0,
                    "tasks": [],
                    "human_notes": [],
                    "active_human_directives": [],
                    "conversations": {},
                    "need_human_reason": "",
                },
            )
            mock_script = tmp_path / "mock_bad_agy.py"
            mock_script.write_text(mock_src, encoding="utf-8")
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["AGY_TEAM_MUTE_CHIME"] = "1"

            cmd_proc = subprocess.run(
                [
                    sys.executable,
                    str(TEAM_DIR / "commander.py"),
                    "--repo",
                    str(repo),
                    "--phase-mode",
                    "blueprint",
                    "--resume-run",
                    "--poll",
                    "0.05",
                    "--non-interactive",
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(cmd_proc.returncode, 2)
            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "NEED_HUMAN")
            raw_dump = protocol.runtime_dir(repo) / "last_plan_raw.txt"
            self.assertTrue(raw_dump.is_file())
            dump_text = raw_dump.read_text(encoding="utf-8")
            self.assertIn("FIRST_BAD_RAW_OUTPUT", dump_text)
            self.assertIn("SECOND_BAD_REPAIR_OUTPUT", dump_text)
            self.assertIn("last_plan_raw.txt", state["need_human_reason"])
            self.assertIn("SECOND_BAD_REPAIR_OUTPUT", state["need_human_reason"])

    def test_infra_429_error_does_not_consume_revision_round(self) -> None:
        mock_src = textwrap.dedent(
            """\
            import json
            import sys

            args = sys.argv[1:]
            prompt = args[args.index("-p") + 1] if "-p" in args else ""

            def emit(cid, text, status="SUCCESS"):
                print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
                print(json.dumps({
                    "event": "result",
                    "result": {"conversation_id": cid, "status": status, "response": text},
                }), flush=True)

            if "You are the Commander planner." in prompt:
                plan = {"tasks": [{"id": "T1", "title": "Fix bug", "instructions": "Edit app.txt", "acceptance": "OK", "tier": "light"}]}
                emit("conv-429-plan", json.dumps(plan))
            elif "Task ID: T1 (round 1)" in prompt:
                print('RESOURCE_EXHAUSTED (code 429): Individual quota reached.', file=sys.stderr, flush=True)
                emit("conv-429-code", "", status="ERROR")
                raise SystemExit(3)
            elif "Task ID: T1 (round 2)" in prompt:
                emit("conv-429-code", "Fixed on r2 after 429.\\n")
            else:
                emit("conv-429-rev", "VERDICT: APPROVE\\nAll good.\\n")
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            mock_script = tmp_path / "mock_429_agy.py"
            mock_script.write_text(mock_src, encoding="utf-8")
            _write_per_task_review_config(repo)
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["AGY_TEAM_MUTE_CHIME"] = "1"

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Handle 429 retry",
                        "--phase-mode", "single", "--max-rounds", "1",
                        "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            self.assertEqual(protocol.load_state(repo)["status"], "DONE")
            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("[INFRA_RETRY]", board_text)
            self.assertIn("[APPROVE] T1 completed in 2 round(s)", board_text)

    def test_resume_after_max_rounds_grants_extra_revision_round(self) -> None:
        mock_src = textwrap.dedent(
            """\
            import json
            import os
            import sys

            args = sys.argv[1:]
            prompt = args[args.index("-p") + 1] if "-p" in args else ""
            log_path = os.environ.get("MOCK_EXTRA_LOG")
            if log_path:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"prompt": prompt}) + "\\n")

            def emit(cid, text):
                print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
                print(json.dumps({
                    "event": "result",
                    "result": {"conversation_id": cid, "status": "SUCCESS", "response": text},
                }), flush=True)

            if "You are the Commander planner." in prompt:
                plan = {"tasks": [{"id": "T1", "title": "Patch", "instructions": "Edit app.txt", "acceptance": "OK", "tier": "light"}]}
                emit("conv-ext-plan", json.dumps(plan))
            elif "task T1 (round 1)" in prompt:
                emit("conv-ext-rev1", "VERDICT: REVISE\\nNeed fix.\\n")
            elif "task T1 (round 2)" in prompt:
                emit("conv-ext-rev2", "VERDICT: APPROVE\\nVerified fix.\\n")
            elif "You are the read-only Reviewer" in prompt:
                emit("conv-ext-fv", "VERDICT: APPROVE\\nAll verified.\\n")
            else:
                emit("conv-ext-code", "Updated app.txt.\\n")
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            mock_script = tmp_path / "mock_extra_agy.py"
            mock_script.write_text(mock_src, encoding="utf-8")
            _write_per_task_review_config(repo)
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_EXTRA_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            cmd_proc = subprocess.Popen(
                [
                    sys.executable, str(TEAM_DIR / "commander.py"),
                    "--repo", str(repo), "--goal", "Verify extra round",
                    "--phase-mode", "single", "--max-rounds", "1",
                    "--poll", "0.05",
                ],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            )
            try:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if protocol.load_state(repo).get("status") == "NEED_HUMAN":
                        break
                    time.sleep(0.05)
                self.assertEqual(protocol.load_state(repo).get("status"), "NEED_HUMAN")
                self.assertIn("Max rounds", protocol.load_state(repo).get("need_human_reason", ""))

                protocol.atomic_write_text(protocol.inbox_path(repo), "RESUME\n")
                cmd_out, cmd_err = cmd_proc.communicate(timeout=25)
                self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_err}\nstdout={cmd_out}")
            finally:
                for p in (cmd_proc, code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(protocol.load_state(repo)["status"], "DONE")
            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("[EXTRA_ROUND] T1 granted r2", board_text)
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(any("Task ID: T1 (round 2)" in c["prompt"] for c in calls))
            self.assertTrue(any("task T1 (round 2)" in c["prompt"] for c in calls))

    def test_clean_git_diff_summary_filters_untracked_and_truncates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            out_dir = repo / "output"
            out_dir.mkdir()
            for i in range(120):
                (out_dir / f"junk_{i}.png").write_text("x", encoding="utf-8")
            (repo / "tracked.txt").write_text("line1\nchanged\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add tracked"], check=True, capture_output=True)
            (repo / "tracked.txt").write_text("line1\nupdated\n", encoding="utf-8")

            summary = protocol.get_clean_git_diff_summary(repo)
            self.assertIn("tracked.txt", summary)
            self.assertNotIn("junk_0.png", summary)
            self.assertNotIn("?? output/", summary)

            for i in range(95):
                f = repo / f"mod_{i:03d}.txt"
                f.write_text("a\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "mod_*.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add many"], check=True, capture_output=True)
            for i in range(95):
                (repo / f"mod_{i:03d}.txt").write_text("b\n" * 4, encoding="utf-8")

            capped = protocol.get_clean_git_diff_summary(repo, max_lines=80, max_chars=3000)
            self.assertLessEqual(len(capped), 3100)
            self.assertIn("truncated:", capped)
            self.assertIn("omitted", capped)

    def test_config_validation_rejects_model_effort_mismatch_and_invalid_model(self) -> None:
        live_cfg = protocol.load_team_config()
        self.assertEqual(protocol.validate_team_config(live_cfg), [])
        self.assertFalse(live_cfg.get("enable_phase_review"))
        self.assertEqual(live_cfg["tiers"]["heavy"]["review"]["model"], "gemini-4-neon-high")
        self.assertEqual(live_cfg["tiers"]["heavy"]["review"]["effort"], "high")
        self.assertEqual(live_cfg["tiers"]["standard"]["code"]["model"], "gemini-4-neon-high")
        self.assertEqual(live_cfg["tiers"]["standard"]["code"]["effort"], "high")

        bad_mismatch = json.loads(json.dumps(live_cfg))
        bad_mismatch["tiers"]["standard"]["code"] = {"model": "gemini-4-neon-high", "effort": "medium", "timeout": 0}
        errs1 = protocol.validate_team_config(bad_mismatch)
        self.assertTrue(any("mismatch" in e for e in errs1), errs1)

        bad_model = json.loads(json.dumps(live_cfg))
        bad_model["tiers"]["heavy"]["review"] = {"model": "gemini-4-carbon-xhigh", "effort": "xhigh", "timeout": 0}
        errs2 = protocol.validate_team_config(bad_model)
        self.assertTrue(any("unknown or unsupported" in e for e in errs2), errs2)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            protocol.atomic_write_json(
                protocol.repo_config_path(repo),
                {"tiers": {"standard": {"code": {"model": "gemini-4-carbon-high", "effort": "medium"}}}},
            )
            proc = subprocess.run(
                [sys.executable, str(TEAM_DIR / "commander.py"), "--repo", str(repo), "--goal", "test", "--phase-mode", "single"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("invalid team config", proc.stdout.lower())

    def test_infra_retry_does_not_escalate_code_or_review_and_high_risk_xhigh(self) -> None:
        cfg = protocol.load_team_config(preset="auto")
        # Infra retry keeps quality_revise_count=0 even when round_num=3
        p_code_infra = protocol.resolve_task_profile(cfg, "code", tier="standard", round_num=3, quality_revise_count=0)
        p_rev_infra = protocol.resolve_task_profile(cfg, "review", tier="standard", round_num=3, quality_revise_count=0)
        self.assertEqual((p_code_infra["tier"], p_code_infra["escalated"]), ("standard", False))
        self.assertEqual((p_rev_infra["tier"], p_rev_infra["escalated"], p_rev_infra["xhigh_escalated"]), ("standard", False, False))

        # High-risk / security task escalates review directly to heavy xhigh
        p_rev_risk = protocol.resolve_task_profile(cfg, "review", tier="standard", round_num=1, quality_revise_count=0, high_risk=True)
        self.assertEqual((p_rev_risk["tier"], p_rev_risk["model"], p_rev_risk["effort"], p_rev_risk["xhigh_escalated"]), ("heavy", "gemini-4-neon-xhigh", "xhigh", True))

        # Two real quality REVISE rounds on standard escalate review to heavy xhigh
        p_rev_r1 = protocol.resolve_task_profile(cfg, "review", tier="standard", round_num=2, quality_revise_count=1)
        self.assertEqual((p_rev_r1["tier"], p_rev_r1["model"], p_rev_r1["xhigh_escalated"]), ("heavy", "gemini-4-neon-high", False))
        p_rev_r2 = protocol.resolve_task_profile(cfg, "review", tier="standard", round_num=3, quality_revise_count=2)
        self.assertEqual((p_rev_r2["tier"], p_rev_r2["model"], p_rev_r2["xhigh_escalated"]), ("heavy", "gemini-4-neon-xhigh", True))

        self.assertEqual(commander._classify_infra_retry({"exit_code": 1, "raw_error": "HTTP 429 RESOURCE_EXHAUSTED", "conversation_id": "c1"}), "quota_429")
        self.assertEqual(commander._classify_infra_retry({"exit_code": 124, "raw_error": "idle_timeout: no output", "conversation_id": "c1"}), "idle_timeout")
        self.assertEqual(commander._classify_infra_retry({"exit_code": 1, "raw_error": "invalid model selection", "conversation_id": None}), "cli_startup_error")
        self.assertEqual(commander._classify_infra_retry({"exit_code": 1, "raw_error": "unit test failed", "conversation_id": "c1"}), "")
        self.assertTrue(commander._is_security_or_high_risk_task({"title": "Fix OIDC callback lock", "instructions": "", "acceptance": ""}))
        self.assertFalse(commander._is_security_or_high_risk_task({"title": "Polish button spacing", "instructions": "CSS tweak", "acceptance": ""}))

    def test_phase_review_disabled_by_default_generates_python_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            _write_per_task_review_config(repo)
            mock_script = tmp_path / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
            call_log = tmp_path / "mock_calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["MOCK_AGY_SCENARIO"] = "blueprint_two_phases"
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            env.pop("MOCK_AGY_MODE", None)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Verify skip phase review",
                        "--phase-mode", "full_auto", "--preset", "auto",
                        "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertFalse(any("closing out phase" in c["prompt"] for c in calls))
            handoff_text = protocol.handoff_path(repo).read_text(encoding="utf-8")
            self.assertIn("enable_phase_review=false", handoff_text)
            self.assertIn("## P1:", handoff_text)
            self.assertIn("## P2:", handoff_text)
            self.assertIn("P1-T1", handoff_text)
            self.assertIn("P2-T1", handoff_text)
            self.assertTrue(protocol.usage_log_path(repo).is_file())
            self.assertIn("## Token Usage Summary", protocol.final_report_path(repo).read_text(encoding="utf-8"))

    def test_code_resume_prompt_slimmed_and_review_resume_on_revise_only(self) -> None:
        task = {
            "id": "T1",
            "title": "Refactor widget",
            "instructions": "DETAILED_INSTRUCTIONS_BODY",
            "acceptance": "DETAILED_ACCEPTANCE_BODY",
        }
        cold_code = commander._build_code_prompt(task, 1, "", [], is_resume=False, has_aoci=True, aoci_usable=False)
        resume_code = commander._build_code_prompt(task, 2, "Fix null guard", ["Directive A"], is_resume=True, has_aoci=True, aoci_usable=False)
        self.assertIn("RESEARCH & BENCHMARK POLICY", cold_code)
        self.assertIn("DETAILED_INSTRUCTIONS_BODY", cold_code)
        self.assertIn("Do NOT call aoci tools", cold_code)
        self.assertNotIn("RESEARCH & BENCHMARK POLICY", resume_code)
        self.assertNotIn("DETAILED_INSTRUCTIONS_BODY", resume_code)
        self.assertNotIn("DETAILED_ACCEPTANCE_BODY", resume_code)
        self.assertIn("Fix null guard", resume_code)
        self.assertIn("Directive A", resume_code)
        self.assertIn("manage_task", resume_code)

        cold_rev = commander._build_review_prompt(task, 1, {"text": "done", "diff_stat": "a.py | 2 +-"}, [], is_resume=False)
        resume_rev = commander._build_review_prompt(task, 2, {"text": "fixed", "diff_stat": "a.py | 1 +-"}, [], is_resume=True)
        self.assertIn("DIFF-FIRST POLICY", cold_rev)
        self.assertIn("DETAILED_INSTRUCTIONS_BODY", cold_rev)
        self.assertNotIn("DETAILED_INSTRUCTIONS_BODY", resume_rev)
        self.assertIn("Incremental git diff summary", resume_rev)

        # End-to-end check: T1 r1 cold review -> REVISE -> T1 r2 resumes same review conv (same tier & directives)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            rev_script = tmp_path / "mock_rev_resume.py"
            _write_per_task_review_config(repo)
            rev_script.write_text(
                """
import json, os, sys
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
with open(os.environ["MOCK_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"prompt": prompt, "resume": resume}) + "\\n")
def emit(cid, text):
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)
if "You are the Commander planner." in prompt:
    emit("c-plan", json.dumps({"tasks": [
        {"id": "T1", "title": "First task", "instructions": "do t1", "acceptance": "t1 ok", "tier": "standard"},
        {"id": "T2", "title": "Second task", "instructions": "do t2", "acceptance": "t2 ok", "tier": "standard"},
    ]}))
elif "Task ID: T1 (round 1)" in prompt:
    emit("c-t1-code", "t1 r1 coded")
elif "Task ID: T1 (round 2)" in prompt:
    emit("c-t1-code", "t1 r2 fixed")
elif "task T1 (round 1)" in prompt:
    emit("c-t1-rev", "VERDICT: REVISE\\nPlease fix edge case.")
elif "task T1 (round 2)" in prompt:
    emit("c-t1-rev", "VERDICT: APPROVE\\nFixed cleanly.")
elif "Task ID: T2 (round 1)" in prompt:
    emit("c-t2-code", "t2 coded")
elif "task T2 (round 1)" in prompt:
    emit("c-t2-rev", "VERDICT: APPROVE\\nT2 ok.")
else:
    emit("c-fv", "VERDICT: APPROVE\\nAll done.")
""",
                encoding="utf-8",
            )
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(rev_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            # Test 1: balanced preset (r2 escalates standard->heavy)
            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Verify review resume",
                        "--phase-mode", "single", "--preset", "balanced",
                        "--max-rounds", "3", "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()
            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            t1_rev1 = next(c for c in calls if "task T1 (round 1)" in c["prompt"])
            t1_rev2 = next(c for c in calls if "task T1 (round 2)" in c["prompt"])
            t2_rev1 = next(c for c in calls if "task T2 (round 1)" in c["prompt"])
            self.assertIsNone(t1_rev1["resume"])
            # Under balanced preset, r2 quality_revise=1 escalates tier standard->heavy so profile changed => fresh context;
            # confirm T2 r1 is always cold.
            self.assertIsNone(t2_rev1["resume"])
            # Verify same-tier resume directly via economy preset below
            self.assertIn("DIFF-FIRST POLICY", t1_rev2["prompt"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            rev_script = tmp_path / "mock_rev_resume_same_tier.py"
            _write_per_task_review_config(repo)
            rev_script.write_text(
                """
import json, os, sys
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
with open(os.environ["MOCK_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"prompt": prompt, "resume": resume}) + "\\n")
def emit(cid, text):
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)
if "You are the Commander planner." in prompt:
    emit("c-plan", json.dumps({"tasks": [{"id": "T1", "title": "Same tier", "instructions": "FULL_INSTR_T1", "acceptance": "t1 ok", "tier": "light"}]}))
elif "Task ID: T1 (round 1)" in prompt:
    emit("c-t1-code", "t1 r1 coded")
elif "Task ID: T1 (round 2)" in prompt:
    emit("c-t1-code", "t1 r2 fixed")
elif "task T1 (round 1)" in prompt:
    emit("c-t1-rev", "VERDICT: REVISE\\nFix typo.")
elif "task T1 (round 2)" in prompt:
    emit("c-t1-rev", "VERDICT: APPROVE\\nOk.")
else:
    emit("c-fv", "VERDICT: APPROVE\\nAll done.")
""",
                encoding="utf-8",
            )
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(rev_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Verify same-tier review resume",
                        "--phase-mode", "single", "--preset", "economy",
                        "--max-rounds", "3", "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()
            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            t1_rev1 = next(c for c in calls if "task T1 (round 1)" in c["prompt"])
            t1_rev2 = next(c for c in calls if "task T1 (round 2)" in c["prompt"])
            self.assertIsNone(t1_rev1["resume"])
            self.assertEqual(t1_rev2["resume"], "c-t1-rev")
            self.assertNotIn("FULL_INSTR_T1", t1_rev2["prompt"])

    def test_aoci_empty_volume_detected_as_unusable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / ".aoci").mkdir()
            (repo / ".aoci" / "config.json").write_text(json.dumps({"index_path": "aoci.txt"}), encoding="utf-8")
            (repo / "aoci.txt").write_text(
                "#AOCI-ROOT-MANIFEST: 1\n"
                "#Volume: id=meta kind=meta path=aoci.meta.txt format=meta-v1 state=enabled\n"
                "#Volume: id=code kind=code path=aoci.code.txt format=object-fras-v2 state=enabled\n",
                encoding="utf-8",
            )
            (repo / "aoci.meta.txt").write_text("some meta\n", encoding="utf-8")
            (repo / "aoci.code.txt").write_text("#AOCI-CODE-VOLUME: 1\n", encoding="utf-8")

            recon = commander.collect_repo_recon(repo)
            self.assertTrue(recon["has_aoci"])
            self.assertFalse(recon["aoci_usable"])
            bp_prompt = commander._build_blueprint_prompt(
                "Optimize app", 3, recon_text=commander.format_repo_recon(recon),
                aoci_usable=recon["aoci_usable"], has_aoci=recon["has_aoci"],
            )
            self.assertNotIn("prefer aoci", bp_prompt)
            self.assertIn("Do NOT call aoci tools", bp_prompt)

            # Adding real entry flips aoci_usable to True
            (repo / "aoci.code.txt").write_text("#AOCI-CODE-VOLUME: 1\nmod src/app.py\n", encoding="utf-8")
            recon2 = commander.collect_repo_recon(repo)
            self.assertTrue(recon2["aoci_usable"])

    def test_transcript_delta_usage_and_usage_report_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brain_dir = tmp_path / "brain"
            cid = "conv-usage-1"
            tfile = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tfile.parent.mkdir(parents=True)
            tfile.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 9000, "output_tokens": 200, "thinking": "abc", "tool_calls": [{}]}) + "\n",
                encoding="utf-8",
            )
            fake_agy = tmp_path / "fake_agy.py"
            fake_agy.write_text(
                """
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
mode_tag = os.environ["FAKE_USAGE_MODE"]
cid = "conv-usage-1"
if mode_tag == "result_usage":
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 500, "cache_read_tokens": 1500, "output_tokens": 50, "thinking_tokens": 20}, "num_turns": 2}}), flush=True)
else:
    p = Path(os.environ["AGY_BRAIN_DIR"]) / cid / ".system_generated" / "logs" / "transcript.jsonl"
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 400, "cache_read_tokens": 1600, "output_tokens": 80, "thinking": "hello", "tool_calls": [{}, {}]}) + "\\n")
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "resumed ok"}}), flush=True)
""",
                encoding="utf-8",
            )
            old_brain = os.environ.get("AGY_BRAIN_DIR")
            old_mode = os.environ.get("FAKE_USAGE_MODE")
            try:
                os.environ["AGY_BRAIN_DIR"] = str(brain_dir)
                os.environ["FAKE_USAGE_MODE"] = "result_usage"
                res1 = run_agy("hi", agy_bin=str(fake_agy), print_progress=False, heartbeat_sec=0)
                self.assertEqual(res1.exit_code, 0)
                self.assertEqual(res1.usage["source"], "transcript")
                self.assertEqual(res1.usage["fresh_in"], 1000)
                self.assertEqual(res1.usage["cache_read"], 9000)
                self.assertEqual(res1.usage["output_tokens"], 200)
                self.assertEqual(res1.usage["cache_hit_ratio"], 0.9)

                os.environ["FAKE_USAGE_MODE"] = "transcript_delta"
                res2 = run_agy("again", resume=cid, agy_bin=str(fake_agy), print_progress=False, heartbeat_sec=0)
                self.assertEqual(res2.exit_code, 0)
                self.assertEqual(res2.usage["source"], "transcript_delta")
                self.assertEqual(res2.usage["calls"], 1)
                self.assertEqual(res2.usage["fresh_in"], 400)
                self.assertEqual(res2.usage["cache_read"], 1600)
                self.assertEqual(res2.usage["output_tokens"], 80)
                self.assertEqual(res2.usage["tool_calls"], 2)
                self.assertEqual(res2.usage["cache_hit_ratio"], 0.8)
            finally:
                if old_brain is None:
                    os.environ.pop("AGY_BRAIN_DIR", None)
                else:
                    os.environ["AGY_BRAIN_DIR"] = old_brain
                if old_mode is None:
                    os.environ.pop("FAKE_USAGE_MODE", None)
                else:
                    os.environ["FAKE_USAGE_MODE"] = old_mode

            repo = tmp_path / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            now_iso = protocol.utc_now_iso()
            protocol.save_state(repo, {"status": "DONE", "phases": [{"id": "P1", "tasks": [{"id": "P1-T1", "status": "DONE"}]}], "tasks": []})
            protocol.append_usage_record(repo, {"ts": now_iso, "phase": "P1", "task_id": "P1-T1", "run_id": "P1-T1-r1-code", "role": "code", "round": 1, "model": "gemini-4-carbon-high", "effort": "high", "tier": "standard", "status": "DONE", "is_retry": False, "retry_reason": "", "calls": 3, "fresh_in": 1000, "cache_read": 9000, "output_tokens": 300})
            protocol.append_usage_record(repo, {"ts": now_iso, "phase": "P1", "task_id": "P1-T1", "run_id": "P1-T1-r1-review", "role": "review", "round": 1, "model": "gemini-4-neon-medium", "effort": "medium", "tier": "standard", "status": "DONE", "is_retry": False, "retry_reason": "", "calls": 2, "fresh_in": 800, "cache_read": 3200, "output_tokens": 200})
            protocol.append_usage_record(repo, {"ts": now_iso, "phase": "P1", "task_id": "P1-T2", "run_id": "P1-T2-r1-code", "role": "code", "round": 1, "model": "gemini-4-carbon-high", "effort": "high", "tier": "standard", "status": "ERROR", "is_retry": True, "retry_reason": "quota_429", "calls": 0, "fresh_in": 0, "cache_read": 0, "output_tokens": 0})
            rep_proc = subprocess.run(
                [sys.executable, str(TEAM_DIR / "usage_report.py"), "--repo", str(repo)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            )
            self.assertEqual(rep_proc.returncode, 0, rep_proc.stderr)
            out = rep_proc.stdout
            for section in ("[1] Top 5", "[2] By Role", "[3] By Model", "[4] By Task", "[5] Overall Cache Hit Ratio", "[6] Rolling", "[7] Average Cost per APPROVED Task", "[8] Wasted Retries"):
                self.assertIn(section, out)
            self.assertIn("quota_429", out)

    def test_resume_usage_uses_transcript_delta_only_never_cumulative_result_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brain_dir = tmp_path / "brain"
            fake_agy = tmp_path / "fake_agy_delta.py"
            fake_agy.write_text(
                """
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
mode = os.environ["FAKE_DELTA_MODE"]
cid = os.environ["FAKE_CID"]
CUM = {"input_tokens": 9000, "cache_read_tokens": 91000, "output_tokens": 7000}
if mode == "resume_new_step":
    p = Path(os.environ["AGY_BRAIN_DIR"]) / cid / ".system_generated" / "logs" / "transcript.jsonl"
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "m", "input_tokens": 300, "cache_read_tokens": 700, "output_tokens": 40}) + "\\n")
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "ok", "usage": CUM}}), flush=True)
elif mode == "resume_429":
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "ERROR", "response": "", "usage": CUM}}), flush=True)
    sys.stderr.write("RESOURCE_EXHAUSTED (code 429): Individual quota reached.\\n")
    sys.exit(3)
else:
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "fresh", "usage": {"input_tokens": 500, "cache_read_tokens": 1500, "output_tokens": 50}}}), flush=True)
""",
                encoding="utf-8",
            )
            old_env = {k: os.environ.get(k) for k in ("AGY_BRAIN_DIR", "FAKE_DELTA_MODE", "FAKE_CID")}
            try:
                os.environ["AGY_BRAIN_DIR"] = str(brain_dir)
                # (a) resume with 1 new transcript step while result.usage is cumulative
                cid_a = "conv-delta-a"
                tfile = brain_dir / cid_a / ".system_generated" / "logs" / "transcript.jsonl"
                tfile.parent.mkdir(parents=True)
                tfile.write_text(
                    json.dumps({"type": "PLANNER_RESPONSE", "model": "m", "input_tokens": 8700, "cache_read_tokens": 90300, "output_tokens": 6960}) + "\n",
                    encoding="utf-8",
                )
                os.environ["FAKE_DELTA_MODE"] = "resume_new_step"
                os.environ["FAKE_CID"] = cid_a
                ra = run_agy("again", resume=cid_a, agy_bin=str(fake_agy), print_progress=False, heartbeat_sec=0)
                self.assertEqual(ra.usage["usage_source"], "transcript_delta")
                self.assertEqual((ra.usage["calls"], ra.usage["fresh_in"], ra.usage["cache_read"], ra.usage["output_tokens"]), (1, 300, 700, 40))

                # (b) resume hits immediate 429: no new transcript step -> zeros, never stale cumulative usage
                cid_b = "conv-delta-b"
                tfile_b = brain_dir / cid_b / ".system_generated" / "logs" / "transcript.jsonl"
                tfile_b.parent.mkdir(parents=True)
                tfile_b.write_text(
                    json.dumps({"type": "PLANNER_RESPONSE", "model": "m", "input_tokens": 9000, "cache_read_tokens": 91000, "output_tokens": 7000}) + "\n",
                    encoding="utf-8",
                )
                os.environ["FAKE_DELTA_MODE"] = "resume_429"
                os.environ["FAKE_CID"] = cid_b
                rb = run_agy("again", resume=cid_b, agy_bin=str(fake_agy), print_progress=False, heartbeat_sec=0)
                self.assertNotEqual(rb.exit_code, 0)
                self.assertEqual(rb.usage["usage_source"], "transcript_delta")
                self.assertEqual((rb.usage["calls"], rb.usage["fresh_in"], rb.usage["cache_read"], rb.usage["output_tokens"]), (0, 0, 0, 0))

                # (c) fresh session without transcript.jsonl falls back to result.usage
                os.environ["FAKE_DELTA_MODE"] = "fresh"
                os.environ["FAKE_CID"] = "conv-delta-c-no-transcript"
                rc_res = run_agy("hello", agy_bin=str(fake_agy), print_progress=False, heartbeat_sec=0)
                self.assertEqual(rc_res.exit_code, 0)
                self.assertEqual(rc_res.usage["usage_source"], "result_usage")
                self.assertEqual((rc_res.usage["fresh_in"], rc_res.usage["cache_read"], rc_res.usage["output_tokens"]), (500, 1500, 50))
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_high_risk_detection_ignores_readonly_redlines_and_catches_real_changes(self) -> None:
        # (a) P3-T5 style read-only verification gate
        self.assertFalse(
            commander._is_security_or_high_risk_task(
                {
                    "title": "Run P3 test, lint, format, and typecheck gates",
                    "instructions": "Run pytest and ruff; verify zero unintended edits to auth.py, oidc.py, admin_guard",
                    "acceptance": "All checks pass with zero unintended edits to auth.py",
                }
            )
        )
        # (b) Chinese red-line prohibition clause
        self.assertFalse(
            commander._is_security_or_high_risk_task(
                {
                    "title": "优化播放页样式",
                    "instructions": "仅优化播放页样式；严禁修改 auth.py、oidc.py、Session Cookie 和限流语义",
                }
            )
        )
        # (c) Unrelated word containing 'auth' substring
        self.assertFalse(
            commander._is_security_or_high_risk_task(
                {
                    "title": "Update author bio label",
                    "instructions": "Display author name in metadata panel",
                }
            )
        )
        # (d) Real security modification
        self.assertTrue(
            commander._is_security_or_high_risk_task(
                {
                    "title": "Harden OIDC callback atomic lock",
                    "instructions": "Harden OIDC callback atomic lock in oidc.py and session cookie flags",
                }
            )
        )
        # (d2) Mixed genuine security modification with trailing preserve suffix
        self.assertTrue(
            commander._is_security_or_high_risk_task(
                {
                    "title": "Harden OIDC callback",
                    "instructions": "Harden OIDC callback atomic lock in oidc.py while preserving existing API",
                }
            )
        )
        # (e) Actual changed_files & code_report diff extraction
        benign = {"title": "Polish UI", "instructions": "CSS tweak"}
        self.assertTrue(commander._is_security_or_high_risk_task(benign, changed_files=["app/auth.py"]))
        self.assertTrue(commander._is_security_or_high_risk_task(benign, changed_files=["app/oidc.py"]))
        self.assertFalse(commander._is_security_or_high_risk_task(benign, changed_files=["frontend/src/author_card.tsx"]))
        extracted = commander._extract_changed_files_from_code_report(
            {
                "task_diff": "diff --git a/app/oidc.py b/app/oidc.py\n+++ b/app/oidc.py\n@@ -1 +1 @@\n",
                "diff_stat": "[diff --stat]\n src/ui.css | 2 +-\n[status --short -uno]\n M app/auth.py\n",
            }
        )
        self.assertIn("app/oidc.py", extracted)
        self.assertIn("app/auth.py", extracted)
        self.assertIn("src/ui.css", extracted)
        self.assertTrue(commander._is_security_or_high_risk_task(benign, changed_files=extracted))

    def test_resume_run_skips_completed_tasks_within_in_progress_phase_p3_t5(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "always_fail.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            protocol.ensure_team_layout(repo)
            protocol.write_blueprint(repo, "# Blueprint\n\n### P3: Backend\n- Scope: finish P3-T5\n")
            protocol.save_state(
                repo,
                {
                    "run_id": "demo-app-like",
                    "goal": "Finish DemoApp",
                    "preset": "auto",
                    "phase_mode": "blueprint",
                    "gate": "",
                    "blueprint_approved": True,
                    "blueprint_path": str(protocol.blueprint_path(repo)),
                    "work_branch": "",
                    "archive_checked": True,
                    "archive_note": "skipped",
                    "current_phase_id": "P3",
                    "current_phase_index": 2,
                    "phases": [
                        {"id": "P1", "title": "Player", "scope": "s1", "status": "DONE", "tasks": [{"id": "P1-T1", "title": "done", "status": "DONE"}]},
                        {"id": "P2", "title": "UX", "scope": "s2", "status": "DONE", "tasks": [{"id": "P2-T1", "title": "done", "status": "DONE"}]},
                        {
                            "id": "P3",
                            "title": "Backend",
                            "scope": "s3",
                            "status": "PENDING",
                            "tasks": [
                                {"id": "P3-T1", "title": "d1", "status": "DONE", "rounds_used": 1},
                                {"id": "P3-T2", "title": "d2", "status": "DONE", "rounds_used": 1},
                                {"id": "P3-T3", "title": "d3", "status": "DONE", "rounds_used": 1},
                                {"id": "P3-T4", "title": "d4", "status": "DONE", "rounds_used": 1},
                                {"id": "P3-T5", "title": "Final P3 task", "instructions": "do p3-t5", "acceptance": "p3-t5 ok", "tier": "standard", "status": "PENDING", "rounds_used": 0},
                            ],
                        },
                    ],
                    "status": "RUNNING",
                    "max_rounds": 3,
                    "max_tasks": 5,
                    "current_task_index": 4,
                    "tasks": [],
                    "human_notes": [],
                    "active_human_directives": [{"id": "H1", "text": "Keep OIDC intact", "covered": False, "injected_into": []}],
                    "conversations": {},
                    "need_human_reason": "Pause requested",
                    "started_at": protocol.utc_now_iso(),
                    "updated_at": protocol.utc_now_iso(),
                },
            )
            mock_script = tmp_path / "mock_p3t5.py"
            mock_script.write_text(
                """
import json, os, sys
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
with open(os.environ["MOCK_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"prompt": prompt}) + "\\n")
def emit(cid, text):
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)
if "Task ID: P3-T5" in prompt:
    emit("c-p3t5-code", "P3-T5 implemented cleanly.")
elif "task P3-T5" in prompt:
    emit("c-p3t5-rev", "VERDICT: APPROVE\\nP3-T5 verified.")
else:
    emit("c-fv", "VERDICT: APPROVE\\nAll done.")
""",
                encoding="utf-8",
            )
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--resume-run",
                        "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()
            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertFalse(any("P1-T1" in c["prompt"] or "P2-T1" in c["prompt"] or "P3-T1" in c["prompt"] or "P3-T4" in c["prompt"] for c in calls if "Task ID:" in c["prompt"]))
            p3t5_code = next(c for c in calls if "Task ID: P3-T5" in c["prompt"])
            self.assertIn("Keep OIDC intact", p3t5_code["prompt"])
            self.assertEqual(protocol.load_state(repo)["status"], "DONE")

    def test_verify_cmds_whitelist_blocks_unsafe_and_truncates_failure(self) -> None:
        import worker as worker_mod

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "ok_check.py").write_text("print('OK')\n", encoding="utf-8")
            (repo / "fail_check.py").write_text(
                "import sys\nfor i in range(60):\n    print(f'ERR_LINE_{i:02d} ' + 'x'*100)\nsys.exit(2)\n",
                encoding="utf-8",
            )
            res = worker_mod.run_safe_verify_cmds(
                repo,
                [
                    "pytest -q && rm -rf /",
                    "echo hi | cat",
                    "python -c \"print(1)\" > out.txt",
                    "powershell -Command Get-Date",
                    "python ok_check.py",
                    "python fail_check.py",
                ],
                timeout_sec=15,
            )
            self.assertTrue(res["ran"])
            self.assertFalse(res["passed"])
            self.assertEqual(res["skipped_unsafe_count"], 4)
            self.assertEqual(res["failed_count"], 1)
            cmds = res["commands"]
            for i in range(4):
                self.assertEqual(cmds[i]["status"], "skipped_unsafe")
            self.assertEqual(cmds[4]["status"], "passed")
            self.assertEqual(cmds[4]["exit_code"], 0)
            self.assertEqual(cmds[5]["status"], "failed")
            self.assertEqual(cmds[5]["exit_code"], 2)
            excerpt = cmds[5]["error_excerpt"]
            self.assertLessEqual(len(excerpt), 2600)
            self.assertLessEqual(len(excerpt.splitlines()), 41)
            self.assertIn("truncated:", excerpt)

            only_unsafe = worker_mod.run_safe_verify_cmds(repo, ["cmd /c dir; whoami"])
            self.assertFalse(only_unsafe["ran"])
            self.assertTrue(only_unsafe["passed"])
            self.assertEqual(only_unsafe["skipped_unsafe_count"], 1)

    def test_verify_gate_fails_back_to_code_without_review_and_caps_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            _write_per_task_review_config(repo)
            (repo / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
            (repo / "check_calc.py").write_text("import calc\nassert calc.VALUE == 42, 'bad value'\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "calc.py", "check_calc.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add calc"], check=True, capture_output=True)

            mock_script = tmp_path / "mock_verify_gate.py"
            mock_script.write_text(
                """
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
with open(os.environ["MOCK_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"prompt": prompt, "resume": resume}) + "\\n")
def emit(cid, text):
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)
if "You are the Commander planner." in prompt:
    emit("c-plan", json.dumps({"tasks": [{
        "id": "T1",
        "title": "Fix VALUE",
        "instructions": "Set VALUE = 42 in calc.py",
        "acceptance": "VALUE equals 42",
        "tier": "standard",
        "target_files": ["calc.py"],
        "verify_cmds": ["python check_calc.py"],
    }]}))
elif "Task ID: T1 (round 1)" in prompt:
    Path("calc.py").write_text("VALUE = 2\\n", encoding="utf-8")
    emit("c-t1-code", "updated to 2")
elif "Task ID: T1 (round 2)" in prompt:
    Path("calc.py").write_text("VALUE = 42\\n", encoding="utf-8")
    emit("c-t1-code", "fixed to 42")
elif "task T1" in prompt:
    emit("c-t1-rev", "VERDICT: APPROVE\\nReceipt and diff look great.")
else:
    emit("c-fv", "VERDICT: APPROVE\\nAll verified.")
""",
                encoding="utf-8",
            )
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Verify python gate",
                        "--phase-mode", "single", "--preset", "auto",
                        "--max-rounds", "3", "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertFalse(any("task T1 (round 1)" in c["prompt"] for c in calls))
            t1_r2_code = next(c for c in calls if "Task ID: T1 (round 2)" in c["prompt"])
            self.assertEqual(t1_r2_code["resume"], "c-t1-code")
            self.assertIn("LOCAL PYTHON VERIFY GATE FAILED", t1_r2_code["prompt"])
            self.assertIn("bad value", t1_r2_code["prompt"])
            t1_r2_rev = next(c for c in calls if "task T1 (round 2)" in c["prompt"])
            self.assertIn("TRUSTED PYTHON VERIFY RECEIPT", t1_r2_rev["prompt"])
            self.assertIn("[passed]", t1_r2_rev["prompt"])
            self.assertIn("Unified diff (git,", t1_r2_rev["prompt"])
            self.assertIn("VALUE = 42", t1_r2_rev["prompt"])
            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("[VERIFY_FAIL]", board_text)

        # Verify exceeding max_verify_retries triggers NEED_HUMAN without dispatching Review
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            (repo / "always_fail.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            protocol.ensure_team_layout(repo)
            protocol.atomic_write_json(protocol.repo_config_path(repo), {"max_verify_retries": 1})
            mock_script = tmp_path / "mock_verify_cap.py"
            mock_script.write_text(
                """
import json, os, sys
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
with open(os.environ["MOCK_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"prompt": prompt}) + "\\n")
def emit(cid, text):
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)
if "You are the Commander planner." in prompt:
    emit("c-plan", json.dumps({"tasks": [{
        "id": "T1",
        "title": "Always fail verify",
        "instructions": "noop",
        "acceptance": "pass",
        "tier": "light",
        "verify_cmds": ["python always_fail.py"],
    }]}))
elif "Task ID: T1" in prompt:
    emit("c-t1-code", "still broken")
else:
    emit("c-rev", "VERDICT: APPROVE\\nshould not run")
""",
                encoding="utf-8",
            )
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Verify cap",
                        "--phase-mode", "single", "--preset", "auto",
                        "--max-rounds", "4", "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 2)
            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "NEED_HUMAN")
            self.assertIn("[VERIFY_FAIL_CAP]", protocol.board_path(repo).read_text(encoding="utf-8"))
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertFalse(any("task T1" in c["prompt"] for c in calls))

    def test_stale_cache_rebuild_triggers_only_when_both_thresholds_met(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = datetime(2026, 12, 20, 15, 0, 0, tzinfo=timezone.utc)
        cfg = {"cache_stale_rebuild_sec": 900, "cache_stale_min_ctx": 30000}
        state = {
            "conv_meta": {
                "c-short-idle": {"last_active_ts": (now - timedelta(seconds=300)).isoformat(), "last_ctx_tokens": 50000},
                "c-small-ctx": {"last_active_ts": (now - timedelta(seconds=1200)).isoformat(), "last_ctx_tokens": 12000},
                "c-both": {"last_active_ts": (now - timedelta(seconds=1200)).isoformat(), "last_ctx_tokens": 45000},
            }
        }
        self.assertFalse(commander._should_rebuild_stale_context(cfg, state, "c-short-idle", now_utc=now)[0])
        self.assertFalse(commander._should_rebuild_stale_context(cfg, state, "c-small-ctx", now_utc=now)[0])
        should, idle_s, ctx = commander._should_rebuild_stale_context(cfg, state, "c-both", now_utc=now)
        self.assertTrue(should)
        self.assertGreaterEqual(idle_s, 900)
        self.assertEqual(ctx, 45000)
        self.assertFalse(commander._should_rebuild_stale_context({"cache_stale_rebuild_sec": 0, "cache_stale_min_ctx": 30000}, state, "c-both", now_utc=now)[0])

        rebuild_prompt = commander._build_stale_rebuild_code_prompt(
            {"id": "T1", "title": "Fix bug", "acceptance": "tests green", "target_files": ["a.py"]},
            2, "fix assertion", ["keep api"], "--- a/a.py\n+++ b/a.py\n+x=1\n",
        )
        self.assertIn("CONTEXT REBUILD NOTE", rebuild_prompt)
        self.assertIn("a.py", rebuild_prompt)
        self.assertIn("Current scoped diff (<=4KB)", rebuild_prompt)
        self.assertIn("fix assertion", rebuild_prompt)

    def test_planner_uses_neon_medium_and_high_calls_soft_warning(self) -> None:
        live_cfg = protocol.load_team_config()
        self.assertEqual(protocol.validate_team_config(live_cfg), [])
        cmd_prof = protocol.resolve_task_profile(live_cfg, "commander")
        plan_prof = protocol.resolve_task_profile(live_cfg, "planner")
        self.assertEqual((cmd_prof["model"], cmd_prof["effort"]), ("gemini-4-neon-high", "high"))
        self.assertEqual((plan_prof["model"], plan_prof["effort"]), ("gemini-4-neon-medium", "medium"))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            commander._record_usage(
                repo,
                phase="P1",
                task_id="P1-T1",
                run_id="P1-T1-r1-code",
                role="code",
                round_num=1,
                profile=plan_prof,
                status="DONE",
                usage={"calls": 31, "fresh_in": 1000, "cache_read": 20000, "output_tokens": 500, "source": "transcript"},
                warn_calls_threshold=30,
            )
            board = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("[WARN:high_calls] P1-T1-r1-code role=code calls=31 > 30", board)

            # Confirm planner CLI receives gemini-4-neon-medium in single mode
            _init_temp_git_repo(repo)
            mock_script = tmp_path / "mock_planner_model.py"
            mock_script.write_text(
                """
import json, os, sys
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
with open(os.environ["MOCK_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"prompt": prompt, "argv": argv}) + "\\n")
def emit(cid, text):
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)
if "You are the Commander planner." in prompt:
    emit("c-plan", json.dumps({"tasks": [{"id": "T1", "title": "t1", "instructions": "do", "acceptance": "ok", "tier": "light", "target_files": ["README.md"]}]}))
elif "Task ID: T1" in prompt:
    emit("c-code", "done")
else:
    emit("c-rev", "VERDICT: APPROVE\\nok")
""",
                encoding="utf-8",
            )
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Verify planner model",
                        "--phase-mode", "single", "--preset", "auto",
                        "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()
            self.assertEqual(cmd_proc.returncode, 0, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            plan_call = next(c for c in calls if "You are the Commander planner." in c["prompt"])
            argv = plan_call["argv"]
            self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon-medium")
            self.assertEqual(argv[argv.index("--effort") + 1], "medium")

    def test_verify_cmds_discovers_repo_venv_and_prepends_path(self) -> None:
        import worker as worker_mod

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            if os.name == "nt":
                venv_bin = repo / ".venv" / "Scripts"
                venv_bin.mkdir(parents=True)
                fake_pytest = venv_bin / "pytest.cmd"
                fake_pytest.write_text("@echo off\necho VENV_TOOL_OK\nexit /b 0\n", encoding="utf-8")
            else:
                venv_bin = repo / ".venv" / "bin"
                venv_bin.mkdir(parents=True)
                fake_pytest = venv_bin / "pytest"
                fake_pytest.write_text("#!/bin/sh\necho VENV_TOOL_OK\nexit 0\n", encoding="utf-8")
                os.chmod(fake_pytest, 0o755)

            old_path = os.environ.get("PATH")
            try:
                os.environ["PATH"] = str(Path(sys.executable).parent)
                res = worker_mod.run_safe_verify_cmds(
                    repo,
                    [
                        "pytest -q",
                        "pytest -q && whoami",
                        "powershell -Command 1",
                        "uv pip install x",
                    ],
                )
                self.assertEqual(os.environ.get("PATH"), str(Path(sys.executable).parent))
            finally:
                if old_path is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = old_path

            self.assertTrue(res["ran"])
            self.assertTrue(res["passed"])
            self.assertEqual(res["not_found_count"], 0)
            self.assertEqual(res["skipped_unsafe_count"], 3)
            self.assertIn(str(venv_bin), res["probed_local_bins"])
            self.assertEqual(res["commands"][0]["status"], "passed")
            for idx in (1, 2, 3):
                self.assertEqual(res["commands"][idx]["status"], "skipped_unsafe")

    def test_verify_cmds_subprocess_env_path_injection(self) -> None:
        import worker as worker_mod

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            if os.name == "nt":
                venv_bin = repo / ".venv" / "Scripts"
                venv_bin.mkdir(parents=True)
                fake_pytest = venv_bin / "pytest.cmd"
                fake_pytest.write_text(
                    "@echo off\n"
                    "if not defined VIRTUAL_ENV exit /b 9\n"
                    "echo PATH_ENTRY=%PATH%\n"
                    "exit /b 0\n",
                    encoding="utf-8",
                )
            else:
                venv_bin = repo / ".venv" / "bin"
                venv_bin.mkdir(parents=True)
                fake_pytest = venv_bin / "pytest"
                fake_pytest.write_text(
                    "#!/bin/sh\n"
                    "[ -n \"$VIRTUAL_ENV\" ] || exit 9\n"
                    "echo \"PATH_ENTRY=$PATH\"\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                os.chmod(fake_pytest, 0o755)

            sub_env, existing_bins, _ = worker_mod._build_verify_env_and_local_bins(repo)
            self.assertIn(str(venv_bin), existing_bins)
            self.assertTrue(sub_env["PATH"].startswith(str(venv_bin)))
            self.assertEqual(sub_env.get("VIRTUAL_ENV"), str(repo / ".venv"))

            old_path = os.environ.get("PATH")
            try:
                os.environ["PATH"] = str(Path(sys.executable).parent)
                res = worker_mod.run_safe_verify_cmds(repo, ["pytest -q"])
                self.assertEqual(os.environ.get("PATH"), str(Path(sys.executable).parent))
            finally:
                if old_path is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = old_path

            self.assertTrue(res["passed"], res)
            self.assertEqual(res["commands"][0]["exit_code"], 0)
            self.assertEqual(res["commands"][0]["status"], "passed")

    def test_commander_not_found_stops_need_human_without_code_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            mock_script = tmp_path / "mock_not_found.py"
            mock_script.write_text(
                """
import json, os, sys
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
with open(os.environ["MOCK_AGY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"prompt": prompt}) + "\\n")
def emit(cid, text):
    print(json.dumps({"event": "init", "conversation_id": cid}), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)
if "You are the Commander planner." in prompt:
    emit("c-plan", json.dumps({"tasks": [{
        "id": "T1",
        "title": "Check missing tool",
        "instructions": "noop",
        "acceptance": "pass",
        "tier": "light",
        "verify_cmds": ["cargo --version"],
    }]}))
elif "Task ID: T1" in prompt:
    emit("c-t1-code", "done coding")
else:
    emit("c-rev", "VERDICT: APPROVE\\nshould not run")
""",
                encoding="utf-8",
            )
            call_log = tmp_path / "calls.jsonl"
            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["MOCK_AGY_LOG"] = str(call_log)
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            # Restrict PATH so 'cargo' is guaranteed missing.
            env["PATH"] = str(Path(sys.executable).parent)

            code_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "code", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            review_proc = subprocess.Popen(
                [sys.executable, str(TEAM_DIR / "worker.py"), "--repo", str(repo), "--role", "review", "--poll", "0.05", "--stop-on-done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                cmd_proc = subprocess.run(
                    [
                        sys.executable, str(TEAM_DIR / "commander.py"),
                        "--repo", str(repo), "--goal", "Verify not_found stops",
                        "--phase-mode", "single", "--preset", "auto",
                        "--max-rounds", "3", "--poll", "0.05", "--non-interactive",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                code_proc.wait(timeout=10)
                review_proc.wait(timeout=10)
            finally:
                for p in (code_proc, review_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for stream in (p.stdout, p.stderr):
                        if stream is not None:
                            stream.close()

            self.assertEqual(cmd_proc.returncode, 2, f"stderr={cmd_proc.stderr}\nstdout={cmd_proc.stdout}")
            state = protocol.load_state(repo)
            self.assertEqual(state["status"], "NEED_HUMAN")
            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("[VERIFY_ENV_MISSING]", board_text)
            calls = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            code_calls = [c for c in calls if "Task ID: T1" in c["prompt"]]
            rev_calls = [c for c in calls if "task T1" in c["prompt"]]
            self.assertEqual(len(code_calls), 1)
            self.assertEqual(len(rev_calls), 0)


    def test_wave1_neon_default_routing_and_xhigh_escalation(self) -> None:
        cfg = protocol.load_team_config()
        self.assertEqual(protocol.validate_team_config(cfg), [])
        expected = {
            "commander": ("gemini-4-neon-high", "high"),
            "planner": ("gemini-4-neon-medium", "medium"),
        }
        for role, pair in expected.items():
            prof = protocol.resolve_task_profile(cfg, role)
            self.assertEqual((prof["model"], prof["effort"]), pair)
        tier_roles = {
            ("light", "code"): ("gemini-4-neon-medium", "medium"),
            ("light", "review"): ("gemini-4-neon-medium", "medium"),
            ("standard", "code"): ("gemini-4-neon-high", "high"),
            ("standard", "review"): ("gemini-4-neon-medium", "medium"),
            ("heavy", "code"): ("gemini-4-neon-high", "high"),
            ("heavy", "review"): ("gemini-4-neon-high", "high"),
        }
        for (tier, role), pair in tier_roles.items():
            prof = protocol.resolve_task_profile(cfg, role, tier=tier, round_num=1)
            self.assertEqual((prof["model"], prof["effort"]), pair)
        routing_blob = json.dumps(
            {
                "commander": cfg["commander"],
                "planner": cfg["planner"],
                "tiers": cfg["tiers"],
            }
        )
        self.assertNotIn("gemini-4-carbon", routing_blob)
        self.assertEqual(protocol.validate_model_effort_pair("gemini-4-carbon-high", "high"), [])
        self.assertTrue(protocol.validate_model_effort_pair("gemini-4-neon-high", "medium"))
        task = {"id": "T1", "title": "Harden auth security", "instructions": "Fix OIDC auth security gate"}
        self.assertTrue(commander._is_security_or_high_risk_task(task))
        self.assertTrue(commander._is_security_or_high_risk_task({"title": "x", "instructions": "y"}, changed_files=["app/oidc.py"]))
        review_risk = protocol.resolve_task_profile(
            cfg, "review", tier="heavy", round_num=1, high_risk=True
        )
        self.assertEqual((review_risk["model"], review_risk["effort"], review_risk["xhigh_escalated"]), ("gemini-4-neon-xhigh", "xhigh", True))
        review_rev2 = protocol.resolve_task_profile(
            cfg, "review", tier="heavy", round_num=3, quality_revise_count=2
        )
        self.assertEqual((review_rev2["model"], review_rev2["effort"], review_rev2["xhigh_escalated"]), ("gemini-4-neon-xhigh", "xhigh", True))
        review_rev1 = protocol.resolve_task_profile(
            cfg, "review", tier="heavy", round_num=2, quality_revise_count=1
        )
        self.assertEqual((review_rev1["model"], review_rev1["effort"]), ("gemini-4-neon-high", "high"))

    def test_wave1_live_status_atomic_activity_detail_osc_and_watch_once(self) -> None:
        import usage_report

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            replace_calls = []
            real_replace = protocol.os.replace

            def spy_replace(src, dst):
                replace_calls.append((str(src), str(dst)))
                return real_replace(src, dst)

            protocol.os.replace = spy_replace
            try:
                protocol.write_live_status(
                    repo,
                    {
                        "phase": "P1",
                        "phase_progress": "1/2",
                        "task_id": "T1",
                        "role": "code",
                        "model": "gemini-4-neon-high",
                        "state_source": "cli_event",
                        "human_action": "正在执行工具 read_file",
                        "detail_target": "D:\\secret-repo\\src\\main.py",
                        "step_started_at": protocol.utc_now_iso(),
                        "step_elapsed_sec": 3,
                        "heartbeat_at": protocol.utc_now_iso(),
                        "cum_recorded_calls": 1,
                        "cum_recorded_fresh_in": 10,
                        "cum_recorded_cache_hit_pct": 20.0,
                        "last_events": ["tool:read_file main.py"],
                    },
                )
            finally:
                protocol.os.replace = real_replace
            self.assertGreaterEqual(len(replace_calls), 1)
            self.assertEqual(list(protocol.team_dir(repo).glob(".live_status.json.*.tmp")), [])
            live = protocol.read_live_status(repo)
            self.assertIsNotNone(live)
            for key in (
                "phase", "phase_progress", "task_id", "role", "model", "state_source",
                "human_action", "detail_target", "step_started_at", "step_elapsed_sec",
                "heartbeat_at", "cum_recorded_calls", "cum_recorded_fresh_in",
                "cum_recorded_cache_hit_pct", "last_events",
            ):
                self.assertIn(key, live)
            self.assertEqual(live["state_source"], "cli_event")
            self.assertNotIn("D:", live["detail_target"])
            self.assertLessEqual(len(live["detail_target"]), 80)
            protocol.write_live_status(repo, {**live, "state_source": "internal_thought"})
            self.assertEqual(protocol.read_live_status(repo)["state_source"], "orchestrator_inferred")
            board_text = protocol.board_path(repo).read_text(encoding="utf-8")
            self.assertIn("## Live Status", board_text)
            self.assertLessEqual(board_text.count("## Live Status"), 1)

            # on_activity detail target sanitization through a real mock turn.
            script = Path(tmp) / "mock_detail.py"
            script.write_text(
                "import json\n"
                "print(json.dumps({'event':'init','conversation_id':'c1'}), flush=True)\n"
                "print(json.dumps({'event':'tool_use','name':'read_file','input':{'path':r'D:\\repo\\src\\main.py','content':'SECRET_CONTENT'}}), flush=True)\n"
                "print(json.dumps({'event':'tool_use','name':'run_command','input':{'command':'python -m pytest --api-key SUPER_SECRET --verbose --long-arg'}}), flush=True)\n"
                "print(json.dumps({'event':'tool_result','name':'run_command','content':'done'}), flush=True)\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'c1','status':'SUCCESS','response':'det'}}), flush=True)\n",
                encoding="utf-8",
            )
            seen: list[tuple[str, str]] = []

            def on_activity(state: str, detail: str = "") -> None:
                seen.append((state, detail))

            rc, _, _, err = run_agy(
                "detail probe",
                cwd=tmp,
                mode="plan",
                timeout=10,
                stream=True,
                agy_bin=str(script),
                print_progress=False,
                heartbeat_sec=0,
                on_activity=on_activity,
            )
            self.assertEqual((rc, err), (0, ""))
            tool_details = [d for s, d in seen if s == "tool:read_file"]
            self.assertTrue(tool_details)
            self.assertIn("main.py", tool_details[0])
            self.assertNotIn("D:", tool_details[0])
            self.assertLessEqual(len(tool_details[0]), 80)
            cmd_details = [d for s, d in seen if s == "tool:run_command"]
            self.assertTrue(cmd_details)
            self.assertEqual(cmd_details[0], "python")
            self.assertFalse(any("SECRET" in d or "--verbose" in d for _, d in seen))

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                protocol.maybe_set_terminal_title("non-tty-title")
            self.assertEqual(buf.getvalue(), "")

            class FakeTTY:
                def __init__(self) -> None:
                    self.data = ""

                def isatty(self) -> bool:
                    return True

                def write(self, value: str) -> int:
                    self.data += value
                    return len(value)

                def flush(self) -> None:
                    pass

            fake_tty = FakeTTY()
            old_stdout = sys.stdout
            sys.stdout = fake_tty  # type: ignore[assignment]
            try:
                protocol.maybe_set_terminal_title("tty-title")
            finally:
                sys.stdout = old_stdout
            self.assertIn("\x1b]0;tty-title\x07", fake_tty.data)

            missing_repo = Path(tmp) / "no-live"
            missing_repo.mkdir()
            protocol.ensure_team_layout(missing_repo)
            utf8_env = dict(os.environ)
            utf8_env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                [sys.executable, str(TEAM_DIR / "usage_report.py"), "--repo", str(missing_repo), "--watch", "--once"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=utf8_env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("live_status.json", proc.stdout)
            proc2 = subprocess.run(
                [sys.executable, str(TEAM_DIR / "usage_report.py"), "--repo", str(repo), "--watch", "--once"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=utf8_env,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertIn("T1", proc2.stdout)
            self.assertIn(usage_report.RECORDED_ESTIMATE_DISCLAIMER, proc2.stdout)

    def test_wave1_board_live_status_and_append_board_barrier_no_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def append_loop() -> None:
                try:
                    barrier.wait(timeout=5)
                    for i in range(15):
                        protocol.append_board(repo, "worker", f"HIST_APPEND_{i}")
                except BaseException as exc:
                    errors.append(exc)

            def status_loop() -> None:
                try:
                    barrier.wait(timeout=5)
                    for i in range(15):
                        protocol.update_board_live_status(
                            repo,
                            {
                                "human_action": f"状态{i}",
                                "state_source": "orchestrator_inferred",
                                "phase": "P1",
                                "phase_progress": f"{i + 1}/15",
                                "task_id": f"T{i}",
                                "role": "code",
                                "model": "gemini-4-neon-high",
                                "detail_target": "",
                                "step_started_at": protocol.utc_now_iso(),
                                "step_elapsed_sec": i,
                                "heartbeat_at": protocol.utc_now_iso(),
                                "cum_recorded_calls": 0,
                                "cum_recorded_fresh_in": 0,
                                "cum_recorded_cache_hit_pct": 0.0,
                                "last_events": [],
                            },
                        )
                except BaseException as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=append_loop)
            t2 = threading.Thread(target=status_loop)
            t1.start()
            t2.start()
            t1.join(timeout=20)
            t2.join(timeout=20)
            self.assertEqual(errors, [])
            text = protocol.board_path(repo).read_text(encoding="utf-8")
            lines = text.splitlines()
            for i in range(15):
                self.assertEqual(sum(1 for ln in lines if ln.endswith(f"HIST_APPEND_{i}")), 1)
            self.assertEqual(text.count("## Live Status"), 1)
            first_hist = min(text.index(f"HIST_APPEND_{i}") for i in range(15))
            self.assertLess(text.index("## Live Status"), first_hist)

    def test_wave1_verify_streaming_bounded_logs_timeout_and_source_slices(self) -> None:
        import worker as worker_mod

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            (repo / "big.py").write_text(
                "for i in range(12000):\n    print('L%05d ' % i + 'x' * 600)\n",
                encoding="utf-8",
            )
            res = worker_mod.run_safe_verify_cmds(
                repo,
                ["python big.py"],
                timeout_sec=30,
                run_id="R1",
                heartbeat_interval_sec=0,
            )
            self.assertTrue(res["passed"])
            cmd = res["commands"][0]
            self.assertEqual(cmd["status"], "passed")
            self.assertTrue(cmd["truncated"])
            self.assertGreaterEqual(cmd["total_lines"], 12000)
            log_path = Path(cmd["log_path"])
            self.assertTrue(log_path.is_absolute())
            self.assertTrue(log_path.is_file())
            self.assertEqual(log_path.name, "R1_1.log")
            self.assertLessEqual(log_path.stat().st_size, worker_mod.VERIFY_LOG_MAX_BYTES + 300)
            self.assertLessEqual(len(cmd["head_excerpt"].splitlines()), 40)
            self.assertLessEqual(len(cmd["tail_excerpt"].splitlines()), 10)
            self.assertIn("log truncated", log_path.read_text(encoding="utf-8", errors="replace"))

            (repo / "slow.py").write_text(
                "import time\nprint('STARTED_LINE', flush=True)\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            t0 = time.monotonic()
            with contextlib.redirect_stdout(buf):
                res2 = worker_mod.run_safe_verify_cmds(
                    repo,
                    ["python slow.py"],
                    timeout_sec=0.7,
                    run_id="R2",
                    heartbeat_interval_sec=0.2,
                )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 8.0)
            cmd2 = res2["commands"][0]
            self.assertEqual(cmd2["status"], "timeout")
            self.assertEqual(cmd2["exit_code"], 124)
            self.assertGreaterEqual(cmd2["total_lines"], 1)
            self.assertIn("STARTED_LINE", Path(cmd2["log_path"]).read_text(encoding="utf-8"))
            self.assertIn("[worker:verify]", buf.getvalue())

            pkg = repo / "pkg"
            pkg.mkdir()
            source = pkg / "sample.py"
            source.write_text("\n".join(f"LINE_{i:03d}" for i in range(1, 101)) + "\n", encoding="utf-8")
            outside = tmp_path / "outside_secret.py"
            outside.write_text("SECRET_OUTSIDE\n", encoding="utf-8")
            (repo / "fail_slice.py").write_text(
                "import sys\n"
                "print('Traceback pkg/sample.py:50: boom')\n"
                "print('outside ../outside_secret.py:1: nope')\n"
                "print(r'C:\\Windows\\win.ini:1: nope')\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )
            res3 = worker_mod.run_safe_verify_cmds(repo, ["python fail_slice.py"], timeout_sec=10, run_id="R3")
            cmd3 = res3["commands"][0]
            self.assertEqual(cmd3["status"], "failed")
            slices = cmd3.get("source_slices", "")
            self.assertIn("pkg/sample.py:50", slices)
            self.assertIn("LINE_050", slices)
            self.assertNotIn("SECRET_OUTSIDE", slices)
            self.assertNotIn("win.ini", slices)
            self.assertLessEqual(len(slices.encode("utf-8")), 2500)

    def test_wave1_scoped_diff_numstat_omissions_rename_binary_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_temp_git_repo(repo)
            files = {
                "src/small.py": "value = 1\n",
                "frontend/dist/app.js": "console.log('old')\n",
                "assets/player/main.js": "old\n",
                "build/out.js": "old\n",
                "package-lock.json": "{}\n",
                "uv.lock": "v1\n",
                "app.min.js": "a\n",
                "bundle.map": "{}",
                "blob.bin": "\x00\x01\x02",
                "old_name.py": "old_name = 1\n",
            }
            for rel, content in files.items():
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.encode("latin-1"))
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "seed"], check=True, capture_output=True)
            (repo / "src/small.py").write_text(
                "\n".join(f"value_{i} = {i}" for i in range(400)) + "\n", encoding="utf-8"
            )
            for rel in ("frontend/dist/app.js", "assets/player/main.js", "build/out.js", "app.min.js"):
                (repo / rel).write_text("changed\n", encoding="utf-8")
            (repo / "package-lock.json").write_text('{"changed": true}\n', encoding="utf-8")
            (repo / "uv.lock").write_text("v2\n", encoding="utf-8")
            (repo / "bundle.map").write_text('{"changed": true}', encoding="utf-8")
            (repo / "blob.bin").write_bytes(b"\x00\x01\x02\x03\x04\x05")
            subprocess.run(["git", "-C", str(repo), "mv", "old_name.py", "new_name.py"], check=True, capture_output=True)
            diff = protocol.get_scoped_git_diff(repo, None, max_bytes=1024, max_lines=200)
            self.assertIn("[tracked diff only; untracked files are not included]", diff)
            self.assertIn("[omitted tracked files (8); stats from git diff --numstat -z]", diff)
            header, body = diff.split("\n\n", 1)
            for rel in (
                "frontend/dist/app.js", "assets/player/main.js", "build/out.js",
                "package-lock.json", "uv.lock", "app.min.js", "bundle.map", "blob.bin",
            ):
                self.assertIn(rel, header)
                self.assertNotIn(rel, body)
            self.assertIn("二进制/不可计数", header)
            self.assertIn("src/small.py", body)
            self.assertIn("truncated:", body)
            self.assertIn("source body incomplete", body)
            self.assertLessEqual(len(body.encode("utf-8")), 1300)

    def test_wave15_prompt_static_prefix_byte_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            task = {
                "id": "T1",
                "title": "Fix widget",
                "instructions": "INSTRUCTIONS_BODY",
                "acceptance": "ACCEPTANCE_BODY",
                "target_files": ["src/widget.py"],
            }
            code_a = commander.build_code_prompt_parts(
                repo, task, 1, "", [], run_id="run-a", timestamp="2026-01-01T00:00:00+00:00",
                is_resume=False, has_aoci=True, aoci_usable=False,
            )
            code_b = commander.build_code_prompt_parts(
                repo, task, 2, "feedback-b", ["directive-b"], run_id="run-b",
                timestamp="2026-01-02T00:00:00+00:00", is_resume=False, has_aoci=True, aoci_usable=False,
            )
            self.assertEqual(
                code_a["STATIC_PREFIX"].encode("utf-8"),
                code_b["STATIC_PREFIX"].encode("utf-8"),
            )
            self.assertTrue(code_a["prompt"].startswith(code_a["STATIC_PREFIX"] + "\n\n"))
            for dynamic in ("run-a", "round 1", "2026-01-01"):
                self.assertNotIn(dynamic, code_a["STATIC_PREFIX"])
            self.assertIn("run-a", code_a["VOLATILE_SUFFIX"])
            self.assertIn("run-b", code_b["VOLATILE_SUFFIX"])
            code_resume = commander.build_code_prompt_parts(
                repo, task, 2, "fb", [], run_id="run-c", timestamp="2026-01-03T00:00:00+00:00",
                is_resume=True, has_aoci=True, aoci_usable=False,
            )
            self.assertEqual(
                code_a["STATIC_PREFIX"].encode("utf-8"),
                code_resume["STATIC_PREFIX"].encode("utf-8"),
            )
            self.assertNotIn("RESEARCH & BENCHMARK POLICY", code_resume["prompt"])

            report_a = {"text": "done-a", "diff_stat": "a.py | 1 +-", "task_diff": "diff A"}
            report_b = {"text": "done-b", "diff_stat": "b.py | 2 +-", "task_diff": "diff B"}
            review_a = commander.build_review_prompt_parts(
                repo, task, 1, report_a, [], run_id="rev-a", timestamp="2026-01-01T00:00:00+00:00"
            )
            review_b = commander.build_review_prompt_parts(
                repo, task, 2, report_b, ["directive"], run_id="rev-b",
                timestamp="2026-01-04T00:00:00+00:00"
            )
            self.assertEqual(
                review_a["STATIC_PREFIX"].encode("utf-8"),
                review_b["STATIC_PREFIX"].encode("utf-8"),
            )
            for dynamic in ("rev-a", "task T1 (round 1)", "2026-01-01", "diff A"):
                self.assertNotIn(dynamic, review_a["STATIC_PREFIX"])
            self.assertIn("diff A", review_a["VOLATILE_SUFFIX"])
            self.assertIn("diff B", review_b["VOLATILE_SUFFIX"])
            self.assertIn("round 2", review_b["VOLATILE_SUFFIX"])

            plan_a = commander.build_planner_prompt_parts(
                repo, "goal-a", 3, run_id="plan-a", timestamp="2026-01-01T00:00:00+00:00"
            )
            plan_b = commander.build_planner_prompt_parts(
                repo, "goal-b", 5, run_id="plan-b", timestamp="2026-01-02T00:00:00+00:00"
            )
            self.assertEqual(
                plan_a["STATIC_PREFIX"].encode("utf-8"),
                plan_b["STATIC_PREFIX"].encode("utf-8"),
            )
            for dynamic in ("plan-a", "goal-a", "2026-01-01"):
                self.assertNotIn(dynamic, plan_a["STATIC_PREFIX"])
            self.assertIn("goal-a", plan_a["VOLATILE_SUFFIX"])

    def test_wave15_findings_injection_truncation_and_missing_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            findings_path = protocol.team_dir(repo) / "findings.md"
            self.assertFalse(findings_path.exists())
            parts_missing = commander.build_code_prompt_parts(
                repo,
                {"id": "T1", "title": "t", "instructions": "i", "acceptance": "a"},
                1,
                "",
                [],
            )
            self.assertNotIn("REPO FINDINGS MEMO", parts_missing["STATIC_PREFIX"])
            self.assertFalse(findings_path.exists())

            findings_path.write_text("RULE_ALPHA\nKeep auth untouched.\n", encoding="utf-8")
            parts_existing = commander.build_code_prompt_parts(
                repo,
                {"id": "T1", "title": "t", "instructions": "i", "acceptance": "a"},
                1,
                "",
                [],
            )
            self.assertIn("REPO FINDINGS MEMO", parts_existing["STATIC_PREFIX"])
            self.assertIn("RULE_ALPHA", parts_existing["STATIC_PREFIX"])
            self.assertIn("TDD", parts_existing["STATIC_PREFIX"])
            self.assertIn("SKILL.md", parts_existing["STATIC_PREFIX"])
            self.assertIn("read_file", parts_existing["STATIC_PREFIX"])
            checklist_lines = commander.BUILTIN_CONCISE_CHECKLIST.splitlines()
            self.assertGreaterEqual(len(checklist_lines), 10)
            self.assertLessEqual(len(checklist_lines), 12)

            findings_path.write_text("X" * 2000, encoding="utf-8")
            parts_long = commander.build_planner_prompt_parts(repo, "goal", 2)
            self.assertIn("[FINDINGS_TRUNCATED]", parts_long["STATIC_PREFIX"])
            self.assertIn("X" * 1500, parts_long["STATIC_PREFIX"])
            self.assertNotIn("X" * 1501, parts_long["STATIC_PREFIX"])

    def test_wave15_probe_stream_json_dry_run_offline(self) -> None:
        probe = TEAM_DIR / "bench" / "probe_stream_json.py"
        self.assertTrue(probe.is_file())
        utf8_env = dict(os.environ)
        utf8_env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, str(probe), "--dry-run"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=utf8_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no online inference call", proc.stdout)
        self.assertIn("FRAME_1:", proc.stdout)
        self.assertIn("FRAME_2:", proc.stdout)
        self.assertIn("FRAME_3:", proc.stdout)
        self.assertIn("transcript.jsonl", proc.stdout)
        self.assertIn("has_input_format=", proc.stdout)


    def test_wave4_helium_pricing_and_eco_preset_preserve_auto(self) -> None:
        import usage_report

        for model, effort in (
            ("gemini-helium-low", "low"),
            ("gemini-helium-medium", "medium"),
            ("gemini-helium-high", "high"),
            ("gemini-helium-xhigh", "xhigh"),
        ):
            self.assertEqual(protocol.validate_model_effort_pair(model, effort), [])
            self.assertTrue(protocol.validate_model_effort_pair(model, "high" if effort != "high" else "low"))
        cfg_auto = protocol.load_team_config(preset="auto")
        self.assertEqual(protocol.validate_team_config(cfg_auto), [])
        self.assertEqual(
            (protocol.resolve_task_profile(cfg_auto, "commander")["model"],
             protocol.resolve_task_profile(cfg_auto, "commander")["effort"]),
            ("gemini-4-neon-high", "high"),
        )
        self.assertEqual(
            (protocol.resolve_task_profile(cfg_auto, "planner")["model"],
             protocol.resolve_task_profile(cfg_auto, "planner")["effort"]),
            ("gemini-4-neon-medium", "medium"),
        )
        for role, tier, expected in (
            ("code", "light", ("gemini-4-neon-medium", "medium")),
            ("code", "standard", ("gemini-4-neon-high", "high")),
            ("review", "standard", ("gemini-4-neon-medium", "medium")),
            ("code", "heavy", ("gemini-4-neon-high", "high")),
            ("review", "heavy", ("gemini-4-neon-high", "high")),
        ):
            prof = protocol.resolve_task_profile(cfg_auto, role, tier=tier, round_num=1)
            self.assertEqual((prof["model"], prof["effort"]), expected)

        cfg_eco = protocol.load_team_config(preset="eco")
        self.assertEqual(cfg_eco["active_preset"], "eco")
        self.assertEqual(protocol.validate_team_config(cfg_eco), [])
        self.assertEqual(
            (protocol.resolve_task_profile(cfg_eco, "planner")["model"],
             protocol.resolve_task_profile(cfg_eco, "planner")["effort"]),
            ("gemini-helium-medium", "medium"),
        )
        for role, tier, expected in (
            ("code", "light", ("gemini-helium-medium", "medium")),
            ("review", "light", ("gemini-helium-medium", "medium")),
            ("review", "standard", ("gemini-helium-medium", "medium")),
            ("code", "standard", ("gemini-4-neon-medium", "medium")),
            ("code", "heavy", ("gemini-4-neon-high", "high")),
            ("review", "heavy", ("gemini-4-neon-high", "high")),
        ):
            prof = protocol.resolve_task_profile(cfg_eco, role, tier=tier, round_num=1)
            self.assertEqual((prof["model"], prof["effort"]), expected)
        eco_risk = protocol.resolve_task_profile(cfg_eco, "review", tier="standard", round_num=1, high_risk=True)
        self.assertEqual((eco_risk["model"], eco_risk["effort"], eco_risk["xhigh_escalated"]), ("gemini-4-neon-xhigh", "xhigh", True))
        eco_rev2 = protocol.resolve_task_profile(cfg_eco, "review", tier="heavy", quality_revise_count=2)
        self.assertEqual((eco_rev2["model"], eco_rev2["effort"], eco_rev2["xhigh_escalated"]), ("gemini-4-neon-xhigh", "xhigh", True))
        self.assertNotIn("gemini-helium-xhigh", json.dumps(cfg_eco["presets"]["eco"]["model_routes"]))
        for role in ("code", "review"):
            for tier in ("light", "standard", "heavy"):
                prof = protocol.resolve_task_profile(cfg_eco, role, tier=tier, round_num=1)
                self.assertNotEqual(prof["model"], "gemini-helium-xhigh")

        pricing = usage_report.load_pricing_reference(None, protocol.load_team_config())
        self.assertIn("gemini-helium-medium", pricing["models"])
        self.assertEqual(pricing["models"]["gemini-helium-medium"]["input_per_million"], 1.5)
        self.assertEqual(pricing["models"]["gemini-helium-medium"]["cache_read_per_million"], 0.075)
        self.assertEqual(pricing["models"]["gemini-helium-medium"]["output_per_million"], 7.5)
        rec = {
            "ts": protocol.utc_now_iso(),
            "phase": "P1",
            "task_id": "T1",
            "run_id": "helium-run",
            "role": "code",
            "round": 1,
            "model": "gemini-helium-medium",
            "effort": "medium",
            "tier": "standard",
            "status": "DONE",
            "is_retry": False,
            "retry_reason": "",
            "calls": 1,
            "fresh_in": 1_000_000,
            "cache_read": 1_000_000,
            "output_tokens": 100_000,
        }
        summary = usage_report.summarize_usage([rec], {"status": "DONE"}, pricing_reference=pricing)
        model_bucket = summary["by_model"]["gemini-helium-medium (medium)"]
        self.assertEqual(model_bucket["fresh_in"], 1_000_000)
        self.assertEqual(model_bucket["cache_read"], 1_000_000)
        self.assertAlmostEqual(summary["recorded_windows"]["windows"]["5h"]["totals"]["estimated_usd"], 2.325, places=6)
        self.assertAlmostEqual(
            summary["recorded_windows"]["windows"]["5h"]["by_model"]["gemini-helium-medium (medium)"]["estimated_usd"],
            2.325,
            places=6,
        )

    def test_wave4_probe_stream_json_contract_and_turn_delta(self) -> None:
        import importlib.util

        probe_path = TEAM_DIR / "bench" / "probe_stream_json.py"
        spec = importlib.util.spec_from_file_location("probe_stream_json", probe_path)
        assert spec is not None and spec.loader is not None
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        prev = {
            "num_turns": 1,
            "duration": 1.25,
            "usage": {"fresh_in": 1000, "cache_read": 500, "output": 120, "output_tokens": 120},
        }
        curr = {
            "num_turns": 2,
            "duration": 2.75,
            "usage": {"fresh_in": 1300, "cache_read": 1700, "output": 250, "output_tokens": 250},
        }
        delta = probe.compute_turn_delta(prev, curr)
        self.assertEqual(delta["num_turns"], 1)
        self.assertAlmostEqual(delta["duration"], 1.5, places=6)
        self.assertEqual(delta["usage"]["fresh_in"], 300)
        self.assertEqual(delta["usage"]["cache_read"], 1200)
        self.assertEqual(delta["usage"]["output"], 130)
        self.assertEqual(delta["usage"]["output_tokens"], 130)
        first = probe.compute_turn_delta(None, curr)
        self.assertEqual(first["usage"]["fresh_in"], 1300)
        cmd = probe.build_live_command("agy", "gemini-4-neon-medium")
        frames = probe.build_three_turn_frames()
        self.assertEqual(probe.validate_live_contract(cmd, frames), [])
        self.assertNotIn("-p", cmd)
        self.assertNotIn("--print", cmd)
        self.assertIn("--input-format", cmd)
        self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertTrue(probe.validate_live_contract([*cmd, "-p"], frames))
        for frame in frames:
            obj = json.loads(frame)
            self.assertEqual(obj.get("event"), "user")
            self.assertIn("content", obj.get("message", {}))
        for bad in ("/model", "/usage", "/model gemini-4-neon-high"):
            with self.assertRaises(ValueError):
                probe.validate_turn_content(bad)
        utf8_env = dict(os.environ)
        utf8_env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, str(probe_path), "--dry-run"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, env=utf8_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("contract_check=OK", proc.stdout)

    def test_wave4_static_prefix_coordinate_rule_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            task = {"id": "T1", "title": "Unit test docs", "instructions": "Add unit tests and README docs", "acceptance": "docs/tests pass"}
            a = commander.build_code_prompt_parts(repo, task, 1, "", [], run_id="r1", timestamp="2026-01-01T00:00:00+00:00")
            b = commander.build_code_prompt_parts(repo, task, 2, "", [], run_id="r2", timestamp="2026-01-02T00:00:00+00:00")
            self.assertEqual(a["STATIC_PREFIX"].encode("utf-8"), b["STATIC_PREFIX"].encode("utf-8"))
            self.assertIn(".aoci/", a["STATIC_PREFIX"])
            self.assertIn("file:line", a["STATIC_PREFIX"])
            self.assertIn("aoci", a["STATIC_PREFIX"].lower())
            self.assertNotIn("r1", a["STATIC_PREFIX"])
            self.assertNotIn("2026-01-01", a["STATIC_PREFIX"])

    def test_wave4_suggest_execution_lane_rules(self) -> None:
        self.assertEqual(commander.suggest_execution_lane("Add unit tests for parser and update README docs", False), "opencode")
        self.assertEqual(commander.suggest_execution_lane("Offline audit of configuration documentation", False), "opencode")
        self.assertEqual(commander.suggest_execution_lane("Boilerplate refactor for YAML config formatting", False), "opencode")
        self.assertEqual(commander.suggest_execution_lane("Fix OIDC authentication security vulnerability", False), "agy-team")
        self.assertEqual(commander.suggest_execution_lane("Core architecture refactor with concurrency", False), "agy-team")
        self.assertEqual(commander.suggest_execution_lane("Update docs only", True), "agy-team")
        parsed = commander.parse_plan_tasks(
            json.dumps({"tasks": [
                {"id": "T1", "title": "Docs update", "instructions": "Update README documentation", "acceptance": "docs ok"},
                {"id": "T2", "title": "Auth hardening", "instructions": "Fix OIDC authentication security", "acceptance": "secure"},
            ]}),
            5,
        )
        self.assertEqual(parsed[0]["lane_hint"], "opencode")
        self.assertEqual(parsed[1]["lane_hint"], "agy-team")


    def test_wave2_plan_mode_flag_guard(self) -> None:
        with self.assertRaises(ValueError):
            agy_runner.validate_cli_mode_flags(["--mode", "plan", "--disable-slash-commands"])
        agy_runner.validate_cli_mode_flags(["--mode", "accept-edits", "--disable-slash-commands"])
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "mock_argv.py"
            log = Path(tmp) / "argv.jsonl"
            script.write_text(
                "import json, os, sys\n"
                "with open(os.environ['MOCK_AGY_LOG'], 'a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "print(json.dumps({'event':'init','conversation_id':'c'}), flush=True)\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'c','status':'SUCCESS','response':'ok'}}), flush=True)\n",
                encoding="utf-8",
            )
            old_log = os.environ.get("MOCK_AGY_LOG")
            os.environ["MOCK_AGY_LOG"] = str(log)
            try:
                rc, text, _, err = run_agy(
                    "probe", cwd=tmp, mode="plan", agy_bin=str(script),
                    print_progress=False, heartbeat_sec=0,
                )
                self.assertEqual((rc, text, err), (0, "ok", ""))
                rc2, _, _, _ = run_agy(
                    "probe", cwd=tmp, mode="accept-edits", agy_bin=str(script),
                    print_progress=False, heartbeat_sec=0,
                )
                self.assertEqual(rc2, 0)
            finally:
                if old_log is None:
                    os.environ.pop("MOCK_AGY_LOG", None)
                else:
                    os.environ["MOCK_AGY_LOG"] = old_log
            argvs = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(argvs[0][argvs[0].index("--mode") + 1], "plan")
            self.assertNotIn("--disable-slash-commands", argvs[0])
            self.assertEqual(argvs[1][argvs[1].index("--mode") + 1], "accept-edits")
            self.assertIn("--disable-slash-commands", argvs[1])
            probe = TEAM_DIR / "bench" / "probe_stream_json.py"
            import importlib.util

            spec = importlib.util.spec_from_file_location("probe_wave2_guard", probe)
            assert spec is not None and spec.loader is not None
            probe_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(probe_mod)
            cmd = probe_mod.build_live_command("agy", "gemini-4-neon-medium")
            self.assertIn("--disable-slash-commands", cmd)
            self.assertNotIn("--mode", cmd)
            bad_cmd = [*cmd, "--mode", "plan"]
            self.assertTrue(
                any("--mode plan" in e for e in probe_mod.validate_live_contract(bad_cmd, probe_mod.build_three_turn_frames()))
            )
            no_disable = [x for x in cmd if x != "--disable-slash-commands"]
            self.assertTrue(
                any("--disable-slash-commands is required" in e for e in probe_mod.validate_live_contract(no_disable, probe_mod.build_three_turn_frames()))
            )

    def test_wave2_warm_session_turn_delta_and_external_elapsed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "warm_mock.py"
            script.write_text(
                "import json, os, sys, time\n"
                "turns = 0\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line:\n"
                "        continue\n"
                "    obj = json.loads(line)\n"
                "    assert obj.get('event') == 'user'\n"
                "    turns += 1\n"
                "    print(json.dumps({'event':'init','conversation_id':'warm-conv-'+str(os.getpid())}), flush=True)\n"
                "    print(json.dumps({'event':'tool_use','name':'read_file','input':{'path':'src/main.py'}}), flush=True)\n"
                "    time.sleep(0.06)\n"
                "    if turns == 1:\n"
                "        usage = {'fresh_in':100,'cache_read':900,'output':20}\n"
                "        nt, dur = 1, 100.0\n"
                "    else:\n"
                "        usage = {'fresh_in':150,'cache_read':1800,'output':35}\n"
                "        nt, dur = 2, 125.0\n"
                "    print(json.dumps({'event':'result','result':{'conversation_id':'warm-conv-'+str(os.getpid()),'status':'SUCCESS','response':'R'+str(turns)+'-'+str(os.getpid()),'num_turns':nt,'duration':dur,'usage':usage}}), flush=True)\n",
                encoding="utf-8",
            )
            session = agy_runner.WarmStreamSession(
                tmp,
                role="code",
                mode="accept-edits",
                model="gemini-4-neon-high",
                effort="high",
                agy_bin=str(script),
                print_progress=False,
                heartbeat_sec=0,
                warm_ttl_sec=90,
                max_context_tokens=80000,
                max_turns=12,
            )
            try:
                r1 = session.run_turn("turn one")
                pid1 = session.pid
                u1 = r1.usage
                self.assertEqual((r1.exit_code, r1.text.split("-")[0]), (0, "R1"))
                self.assertEqual((u1["fresh_in"], u1["cache_read"], u1["output_tokens"]), (100, 900, 20))
                self.assertEqual(u1["session_mode"], "stream_json")
                self.assertEqual(u1["state_source"], "warm_stream_json")
                self.assertGreater(u1["elapsed_sec"], 0.0)
                self.assertLess(u1["elapsed_sec"], 10.0)
                r2 = session.run_turn("turn two")
                pid2 = session.pid
                u2 = r2.usage
                self.assertEqual(pid1, pid2)
                self.assertEqual((u2["fresh_in"], u2["cache_read"], u2["output_tokens"]), (50, 900, 15))
                self.assertEqual(u2["num_turns_delta"], 1)
                self.assertGreater(u2["elapsed_sec"], 0.0)
                self.assertNotEqual(u2["elapsed_sec"], 25.0)
                self.assertLess(u2["elapsed_sec"], 10.0)
                self.assertEqual(u2["duration_sec"], u2["elapsed_sec"])
                self.assertEqual(session.fallback_count, 0)
                with self.assertRaises(ValueError):
                    session.run_turn("/model")
            finally:
                session.close()

    def test_wave2_warm_session_rotation_identity_ttl_context_and_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "warm_rotate.py"
            script.write_text(
                "import json, os, sys\n"
                "turns = 0\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line:\n"
                "        continue\n"
                "    obj = json.loads(line)\n"
                "    turns += 1\n"
                "    fresh = 40000 if os.environ.get('WARM_BIG') == '1' else 100\n"
                "    cache = 40000 if os.environ.get('WARM_BIG') == '1' else 900\n"
                "    print(json.dumps({'event':'result','result':{'conversation_id':'c-'+str(os.getpid()),'status':'SUCCESS','response':str(os.getpid()),'num_turns':turns,'duration':1.0,'usage':{'fresh_in':fresh*turns,'cache_read':cache*turns,'output':10}}}), flush=True)\n",
                encoding="utf-8",
            )

            def make_session(**kwargs):
                return agy_runner.WarmStreamSession(
                    tmp,
                    role="code",
                    mode="accept-edits",
                    model="m1",
                    effort="high",
                    agy_bin=str(script),
                    print_progress=False,
                    heartbeat_sec=0,
                    **kwargs,
                )

            # identity change (role/model)
            s = make_session(warm_ttl_sec=90, max_context_tokens=10_000_000, max_turns=10)
            try:
                t1 = s.run_turn("a")
                old_pid = s.pid
                t2 = s.run_turn("b", role="review")
                self.assertNotEqual(s.pid, old_pid)
                self.assertIn("identity_changed", s.rotation_reasons)
                old_pid2 = s.pid
                t3 = s.run_turn("c", model="m2")
                self.assertNotEqual(s.pid, old_pid2)
                self.assertNotEqual(t1.text, t2.text)
                self.assertNotEqual(t2.text, t3.text)
            finally:
                s.close()

            # warm TTL expiry
            s = make_session(warm_ttl_sec=0.05, max_context_tokens=10_000_000, max_turns=10)
            try:
                s.run_turn("a")
                old_pid = s.pid
                time.sleep(0.08)
                s.run_turn("b")
                self.assertNotEqual(s.pid, old_pid)
                self.assertIn("warm_ttl_expired", s.rotation_reasons)
            finally:
                s.close()

            # context token limit (default 80000 threshold behavior)
            old_big = os.environ.get("WARM_BIG")
            os.environ["WARM_BIG"] = "1"
            try:
                s = make_session(warm_ttl_sec=90, max_context_tokens=80000, max_turns=10)
                try:
                    s.run_turn("a")
                    self.assertGreaterEqual(s.context_tokens, 80000)
                    old_pid = s.pid
                    s.run_turn("b")
                    self.assertNotEqual(s.pid, old_pid)
                    self.assertIn("context_limit", s.rotation_reasons)
                finally:
                    s.close()
            finally:
                if old_big is None:
                    os.environ.pop("WARM_BIG", None)
                else:
                    os.environ["WARM_BIG"] = old_big

            # max turns limit
            s = make_session(warm_ttl_sec=90, max_context_tokens=10_000_000, max_turns=1)
            try:
                s.run_turn("a")
                old_pid = s.pid
                s.run_turn("b")
                self.assertNotEqual(s.pid, old_pid)
                self.assertIn("max_turns", s.rotation_reasons)
            finally:
                s.close()

    def test_wave2_warm_session_fault_falls_back_to_legacy_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "warm_fail.py"
            log = Path(tmp) / "calls.log"
            script.write_text(
                "import json, os, sys\n"
                "with open(os.environ['WARM_FAIL_LOG'], 'a', encoding='utf-8') as fh:\n"
                "    fh.write('legacy' if '-p' in sys.argv[1:] else 'warm')\n"
                "    fh.write('\\n')\n"
                "if '-p' in sys.argv[1:]:\n"
                "    print(json.dumps({'event':'init','conversation_id':'legacy-conv'}), flush=True)\n"
                "    print(json.dumps({'event':'result','result':{'conversation_id':'legacy-conv','status':'SUCCESS','response':'LEGACY_OK','usage':{'input_tokens':10,'cache_read_tokens':0,'output_tokens':5,'num_turns':1}}}), flush=True)\n"
                "    sys.exit(0)\n"
                "sys.stderr.write('warm crashed intentionally\\n')\n"
                "sys.stderr.flush()\n"
                "sys.exit(3)\n",
                encoding="utf-8",
            )
            old_log = os.environ.get("WARM_FAIL_LOG")
            os.environ["WARM_FAIL_LOG"] = str(log)
            session = agy_runner.WarmStreamSession(
                tmp,
                role="code",
                mode="accept-edits",
                model="m1",
                effort="high",
                agy_bin=str(script),
                print_progress=False,
                heartbeat_sec=0,
            )
            try:
                res = session.run_turn("do work")
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(res.text, "LEGACY_OK")
                self.assertEqual(res.usage["state_source"], "legacy_fallback")
                self.assertEqual(res.usage["session_mode"], "stream_json")
                self.assertIn("warm_process_exit_3", res.usage["fallback_reason"])
                self.assertEqual(session.fallback_count, 1)
                self.assertFalse(session.is_running)
                lines = log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines, ["warm", "legacy"])
            finally:
                if old_log is None:
                    os.environ.pop("WARM_FAIL_LOG", None)
                else:
                    os.environ["WARM_FAIL_LOG"] = old_log

    def test_noplan_stream_json_warm_and_probe_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess_plan = agy_runner.WarmStreamSession(
                tmp, role="review", mode="plan", model="m1", effort="high",
                agy_bin="agy", print_progress=False, heartbeat_sec=0,
            )
            try:
                cmd_plan = sess_plan._build_command()
                self.assertIn("--disable-slash-commands", cmd_plan)
                self.assertNotIn("--mode", cmd_plan)
                self.assertNotIn("-p", cmd_plan)
                self.assertNotIn("--print", cmd_plan)
                self.assertEqual(cmd_plan[cmd_plan.index("--input-format") + 1], "stream-json")
                self.assertEqual(cmd_plan[cmd_plan.index("--output-format") + 1], "stream-json")
                agy_runner.validate_cli_mode_flags(cmd_plan)
            finally:
                sess_plan.close()
            sess_code = agy_runner.WarmStreamSession(
                tmp, role="code", mode="accept-edits", model="m1", effort="high",
                agy_bin="agy", print_progress=False, heartbeat_sec=0,
            )
            try:
                cmd_code = sess_code._build_command()
                self.assertIn("--disable-slash-commands", cmd_code)
                self.assertEqual(cmd_code[cmd_code.index("--mode") + 1], "accept-edits")
            finally:
                sess_code.close()
        probe = TEAM_DIR / "bench" / "probe_stream_json.py"
        import importlib.util

        spec = importlib.util.spec_from_file_location("probe_noplan", probe)
        assert spec is not None and spec.loader is not None
        probe_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe_mod)
        probe_cmd = probe_mod.build_live_command("agy", "gemini-4-neon-medium")
        self.assertIn("--disable-slash-commands", probe_cmd)
        self.assertNotIn("--mode", probe_cmd)
        self.assertNotIn("-p", probe_cmd)
        self.assertEqual(probe_mod.validate_live_contract(probe_cmd, probe_mod.build_three_turn_frames()), [])

    def test_warm_session_429_reclaims_without_legacy_and_broken_pipe_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Result-level 429/quota error: kill/reap and never call legacy -p.
            script429 = Path(tmp) / "warm_429_result.py"
            log429 = Path(tmp) / "calls429.log"
            script429.write_text(
                "import json, os, sys, time\n"
                "with open(os.environ['WARM429_LOG'], 'a', encoding='utf-8') as fh:\n"
                "    fh.write('legacy' if '-p' in sys.argv[1:] else 'warm')\n"
                "    fh.write('\\n')\n"
                "if '-p' in sys.argv[1:]:\n"
                "    print(json.dumps({'event':'init','conversation_id':'legacy-c'}), flush=True)\n"
                "    print(json.dumps({'event':'result','result':{'conversation_id':'legacy-c','status':'SUCCESS','response':'LEGACY_SHOULD_NOT_RUN'}}), flush=True)\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'c429','status':'ERROR','error':'RESOURCE_EXHAUSTED (code 429): quota reached'}}), flush=True)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            old_log = os.environ.get("WARM429_LOG")
            os.environ["WARM429_LOG"] = str(log429)
            try:
                s429 = agy_runner.WarmStreamSession(
                    tmp, role="code", mode="accept-edits", model="m1", effort="high",
                    agy_bin=str(script429), print_progress=False, heartbeat_sec=0,
                )
                t0 = time.monotonic()
                r429 = s429.run_turn("quota test")
                elapsed = time.monotonic() - t0
                self.assertEqual(r429.exit_code, 429)
                self.assertIn("warm_429_quota", r429.raw_error)
                self.assertIn("legacy fallback skipped", r429.raw_error)
                self.assertEqual(r429.usage["state_source"], "warm_stream_json_rate_limited")
                self.assertEqual(r429.usage["fallback_skipped_reason"], "429_quota_no_legacy_retry")
                self.assertEqual(s429.fallback_count, 0)
                self.assertEqual(s429.rate_limit_skip_count, 1)
                self.assertFalse(s429.is_running)
                self.assertLess(elapsed, 8.0)
                self.assertEqual(log429.read_text(encoding="utf-8").splitlines(), ["warm"])
            finally:
                if old_log is None:
                    os.environ.pop("WARM429_LOG", None)
                else:
                    os.environ["WARM429_LOG"] = old_log

            # Process-level stderr 429/quota also skips legacy fallback.
            script_stderr = Path(tmp) / "warm_429_stderr.py"
            log_stderr = Path(tmp) / "calls_stderr.log"
            script_stderr.write_text(
                "import json, os, sys\n"
                "with open(os.environ['WARM429_STDERR_LOG'], 'a', encoding='utf-8') as fh:\n"
                "    fh.write('legacy' if '-p' in sys.argv[1:] else 'warm')\n"
                "    fh.write('\\n')\n"
                "if '-p' in sys.argv[1:]:\n"
                "    print(json.dumps({'event':'init','conversation_id':'legacy-c'}), flush=True)\n"
                "    print(json.dumps({'event':'result','result':{'conversation_id':'legacy-c','status':'SUCCESS','response':'LEGACY_SHOULD_NOT_RUN'}}), flush=True)\n"
                "    sys.exit(0)\n"
                "sys.stderr.write('RESOURCE_EXHAUSTED (code 429): Individual quota reached.\\n')\n"
                "sys.stderr.flush()\n"
                "sys.exit(3)\n",
                encoding="utf-8",
            )
            old_stderr_log = os.environ.get("WARM429_STDERR_LOG")
            os.environ["WARM429_STDERR_LOG"] = str(log_stderr)
            try:
                s429b = agy_runner.WarmStreamSession(
                    tmp, role="code", mode="accept-edits", model="m1", effort="high",
                    agy_bin=str(script_stderr), print_progress=False, heartbeat_sec=0,
                )
                r429b = s429b.run_turn("quota stderr test")
                self.assertEqual(r429b.exit_code, 429)
                self.assertEqual(s429b.fallback_count, 0)
                self.assertFalse(s429b.is_running)
                self.assertEqual(log_stderr.read_text(encoding="utf-8").splitlines(), ["warm"])
            finally:
                if old_stderr_log is None:
                    os.environ.pop("WARM429_STDERR_LOG", None)
                else:
                    os.environ["WARM429_STDERR_LOG"] = old_stderr_log

            # Broken pipe/EOF (rc=0, no result) still falls back to legacy -p once.
            script_pipe = Path(tmp) / "warm_pipe.py"
            log_pipe = Path(tmp) / "calls_pipe.log"
            script_pipe.write_text(
                "import json, os, sys\n"
                "with open(os.environ['WARM_PIPE_LOG'], 'a', encoding='utf-8') as fh:\n"
                "    fh.write('legacy' if '-p' in sys.argv[1:] else 'warm')\n"
                "    fh.write('\\n')\n"
                "if '-p' in sys.argv[1:]:\n"
                "    print(json.dumps({'event':'init','conversation_id':'legacy-c'}), flush=True)\n"
                "    print(json.dumps({'event':'result','result':{'conversation_id':'legacy-c','status':'SUCCESS','response':'LEGACY_OK'}}), flush=True)\n"
                "    sys.exit(0)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            old_pipe_log = os.environ.get("WARM_PIPE_LOG")
            os.environ["WARM_PIPE_LOG"] = str(log_pipe)
            try:
                spipe = agy_runner.WarmStreamSession(
                    tmp, role="code", mode="accept-edits", model="m1", effort="high",
                    agy_bin=str(script_pipe), print_progress=False, heartbeat_sec=0,
                )
                rpipe = spipe.run_turn("broken pipe test")
                self.assertEqual(rpipe.exit_code, 0)
                self.assertEqual(rpipe.text, "LEGACY_OK")
                self.assertEqual(rpipe.usage["state_source"], "legacy_fallback")
                self.assertEqual(spipe.fallback_count, 1)
                self.assertFalse(spipe.is_running)
                lines = log_pipe.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines, ["warm", "legacy"])
            finally:
                if old_pipe_log is None:
                    os.environ.pop("WARM_PIPE_LOG", None)
                else:
                    os.environ["WARM_PIPE_LOG"] = old_pipe_log

    def test_wave2_legacy_default_and_probe_max_turns(self) -> None:
        cfg = protocol.load_team_config()
        settings = protocol.session_settings(cfg)
        self.assertEqual(settings["session_mode"], "legacy")
        self.assertEqual(settings["warm_ttl_sec"], 90)
        self.assertEqual(settings["max_context_tokens"], 80000)
        self.assertEqual(settings["max_turns"], 12)
        # Legacy default remains -p based with no stream-json input flags.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "legacy_mock.py"
            log = Path(tmp) / "argv.txt"
            script.write_text(
                "import json, os, sys\n"
                "open(os.environ['LEGACY_ARGV_LOG'],'w',encoding='utf-8').write(json.dumps(sys.argv[1:]))\n"
                "print(json.dumps({'event':'init','conversation_id':'legacy-c'}), flush=True)\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'legacy-c','status':'SUCCESS','response':'LEGACY'}}), flush=True)\n",
                encoding="utf-8",
            )
            old_log = os.environ.get("LEGACY_ARGV_LOG")
            os.environ["LEGACY_ARGV_LOG"] = str(log)
            try:
                rc, text, cid, err = run_agy(
                    "legacy prompt", cwd=tmp, mode="accept-edits", agy_bin=str(script),
                    print_progress=False, heartbeat_sec=0,
                )
            finally:
                if old_log is None:
                    os.environ.pop("LEGACY_ARGV_LOG", None)
                else:
                    os.environ["LEGACY_ARGV_LOG"] = old_log
            self.assertEqual((rc, text, cid, err), (0, "LEGACY", "legacy-c", ""))
            argv = json.loads(log.read_text(encoding="utf-8"))
            self.assertIn("-p", argv)
            self.assertNotIn("--input-format", argv)
            self.assertIn("--disable-slash-commands", argv)
        probe = TEAM_DIR / "bench" / "probe_stream_json.py"
        utf8_env = dict(os.environ)
        utf8_env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, str(probe), "--dry-run", "--max-turns", "2"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, env=utf8_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("max_turns=2", proc.stdout)
        self.assertIn("FRAME_2:", proc.stdout)
        self.assertNotIn("FRAME_3:", proc.stdout)
        self.assertIn("contract_check=OK", proc.stdout)


    def test_wave1_usage_exclude_disclaimer_and_budget_guard_single_source(self) -> None:
        import argparse
        from datetime import datetime, timezone
        import usage_report

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            protocol.ensure_team_layout(repo)
            now = datetime.now(timezone.utc)
            protocol.append_usage_record(
                repo,
                {"ts": now.isoformat(), "phase": "P1", "task_id": "T1", "run_id": "run-big", "role": "code", "round": 1, "model": "gemini-4-neon-high", "effort": "high", "tier": "standard", "status": "DONE", "is_retry": False, "retry_reason": "", "calls": 5, "fresh_in": 2_000_000, "cache_read": 0, "output_tokens": 1_000_000},
            )
            protocol.append_usage_record(
                repo,
                {"ts": now.isoformat(), "phase": "P2", "task_id": "T2", "run_id": "run-keep", "role": "review", "round": 1, "model": "gemini-4-neon-medium", "effort": "medium", "tier": "standard", "status": "DONE", "is_retry": False, "retry_reason": "", "calls": 2, "fresh_in": 1000, "cache_read": 2000, "output_tokens": 100},
            )
            records = protocol.read_usage_records(repo)
            summary = usage_report.summarize_recorded_windows(
                records, now_utc=now, exclude_run_ids=["run-big"]
            )
            self.assertIn("usage.jsonl", summary["disclaimer"])
            self.assertEqual(summary["exclude_run_ids"], ["run-big"])
            self.assertEqual(summary["windows"]["5h"]["totals"]["runs"], 1)
            self.assertEqual(summary["windows"]["7d"]["totals"]["fresh_in"], 1000)
            self.assertGreater(summary["windows"]["5h"]["totals"]["estimated_usd"], 0.0)
            self.assertIn("P2", summary["windows"]["5h"]["by_phase"])
            utf8_env = dict(os.environ)
            utf8_env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                [sys.executable, str(TEAM_DIR / "usage_report.py"), "--repo", str(repo), "--json", "--exclude-run-ids", "run-big"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=utf8_env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["recorded_windows"]["exclude_run_ids"], ["run-big"])
            self.assertIn("usage.jsonl", payload["recorded_windows"]["disclaimer"])
            text_proc = subprocess.run(
                [sys.executable, str(TEAM_DIR / "usage_report.py"), "--repo", str(repo), "--exclude-run-ids", "run-big"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=utf8_env,
            )
            self.assertEqual(text_proc.returncode, 0, text_proc.stderr)
            self.assertIn(usage_report.RECORDED_ESTIMATE_DISCLAIMER, text_proc.stdout)
            self.assertIn("Excluded run_ids", text_proc.stdout)

            cfg = protocol.load_team_config()
            self.assertEqual(cfg["budget_guards"]["max_recorded_est_5h_usd"], 0)
            self.assertEqual(cfg["budget_guards"]["max_recorded_est_7d_usd"], 0)
            state = {"status": "RUNNING", "current_phase_id": "P1", "phases": []}
            args = argparse.Namespace(non_interactive=True, poll=0.01)
            blocked, _ = commander._check_budget_guard(repo, cfg, state, args)
            self.assertFalse(blocked)
            cfg_guard = json.loads(json.dumps(cfg))
            cfg_guard["budget_guards"] = {"max_recorded_est_5h_usd": 0.000001, "max_recorded_est_7d_usd": 0}
            blocked2, reason2 = commander._check_budget_guard(repo, cfg_guard, state, args)
            self.assertTrue(blocked2)
            self.assertIn("BUDGET_GUARD", reason2)
            self.assertEqual(state["status"], "NEED_HUMAN")
            self.assertEqual(state["gate"], "BUDGET_GUARD")


if __name__ == "__main__":
    unittest.main()
