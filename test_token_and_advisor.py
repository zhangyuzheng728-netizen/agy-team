"""Offline unit tests for agy-team token-saving foundation and Gemini Web Advisor hooks."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import commander
import protocol
import web_advisor
import worker


def _base_cfg(**overrides) -> dict:
    cfg = protocol.load_team_config(None)
    cfg.update(overrides)
    return cfg


class TestTokenFoundationAndWebAdvisor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        protocol.ensure_team_layout(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # (a) Coarse splitting + 3-tier review_policy
    def test_single_coarse_splitting_and_review_policy_resolution(self) -> None:
        cfg = _base_cfg(
            single_max_tasks=3,
            review_policy_single="phase_end",
            review_policy_blueprint="milestone",
        )
        self.assertEqual(commander.resolve_single_max_tasks(cfg), 3)
        self.assertEqual(commander.resolve_review_policy(cfg, "single"), "phase_end")
        self.assertEqual(commander.resolve_review_policy(cfg, "blueprint"), "milestone")

        prompt = commander._build_planner_prompt(
            "Build feature X",
            3,
            phase_mode="single",
            repo=self.repo,
        )
        self.assertIn("SINGLE-MODE COARSE SPLITTING CONSTRAINT", prompt)
        self.assertIn("不超过 3", prompt)

        bp_prompt = commander._build_planner_prompt(
            "Build feature X",
            6,
            phase_mode="blueprint",
            repo=self.repo,
        )
        self.assertNotIn("SINGLE-MODE COARSE SPLITTING CONSTRAINT", bp_prompt)

    def test_review_policy_phase_end_and_milestone_skip_per_task_review(self) -> None:
        for policy, tier, expected_status in (
            ("phase_end", "heavy", "deferred"),
            ("milestone", "standard", "skipped"),
        ):
            repo_sub = self.repo / f"case_{policy}_{tier}"
            protocol.ensure_team_layout(repo_sub)
            team_cfg = _base_cfg(
                review_policy_single=policy,
                review_policy_blueprint=policy,
                web_advisor={"enabled": False},
            )
            state = {
                "goal": "test",
                "phase_mode": "single" if policy == "phase_end" else "blueprint",
                "conversations": {},
                "active_human_directives": [],
                "tasks": [],
            }
            task = {
                "id": "T1",
                "title": "Simple change",
                "instructions": "Edit file",
                "acceptance": "Works",
                "tier": tier,
                "status": "PENDING",
                "rounds_used": 0,
            }
            args = argparse.Namespace(max_rounds=2, poll=0.01, non_interactive=True, check_interval=60)
            code_report = {
                "run_id": "T1-r1-code",
                "status": "DONE",
                "exit_code": 0,
                "text": "Implemented cleanly.",
                "files_changed": ["app.py"],
            }
            dispatched_roles: list[str] = []

            def _fake_write_task(r: Path, role: str, payload: dict) -> Path:
                dispatched_roles.append(role)
                return protocol.task_path(r, role)

            with (
                mock.patch.object(protocol, "load_team_config", return_value=team_cfg),
                mock.patch.object(protocol, "write_task", side_effect=_fake_write_task),
                mock.patch.object(commander, "_wait_for_report", return_value=(code_report, "")),
            ):
                status, _ = commander._run_phase_task_round_loop(
                    repo_sub, state, task, team_cfg, args, {}, reset_first_round=True
                )

            self.assertEqual(status, "DONE")
            self.assertEqual(dispatched_roles, ["code"])
            self.assertEqual(task.get("review_status"), expected_status)

    # (b) Pure-stdlib non-Git snapshot unified diff + inline/pointer fallback
    def test_non_git_snapshot_diff_and_inline_vs_pointer_fallback(self) -> None:
        (self.repo / "main.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "__pycache__").mkdir(exist_ok=True)
        (self.repo / "__pycache__" / "junk.pyc").write_bytes(b"\x00\x01\x02")
        (self.repo / "big.txt").write_text("A" * (worker.SNAPSHOT_MAX_FILE_BYTES + 100), encoding="utf-8")

        before = worker.capture_workspace_snapshot(self.repo)
        self.assertIn("main.py", before)
        self.assertNotIn("__pycache__/junk.pyc", before)
        self.assertNotIn("big.txt", before)

        (self.repo / "main.py").write_text("x = 2\ny = 3\n", encoding="utf-8")
        (self.repo / "added.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")
        after = worker.capture_workspace_snapshot(self.repo)

        files_changed, unified = worker.compute_snapshot_diff(before, after)
        self.assertEqual(files_changed, ["added.py", "main.py"])
        self.assertIn("-x = 1", unified)
        self.assertIn("+x = 2", unified)
        self.assertIn("+def hello():", unified)

        saved = worker.write_snapshot_diff_file(self.repo, "T1-r1-code", unified)
        self.assertTrue(saved.is_file())

        # Inline when <= threshold
        ctx_inline = worker.build_review_diff_context(
            self.repo,
            git_diff="",
            diff_file=saved,
            files_changed=files_changed,
            inline_diff_max_bytes=14000,
        )
        self.assertEqual(ctx_inline["mode"], "inline")
        self.assertIn(worker.INLINE_DIFF_HARD_CONSTRAINT, ctx_inline["prompt_block"])
        self.assertIn("+def hello():", ctx_inline["prompt_block"])

        # Pointer + summary when > threshold
        ctx_ptr = worker.build_review_diff_context(
            self.repo,
            git_diff="",
            diff_file=saved,
            files_changed=files_changed,
            inline_diff_max_bytes=20,
        )
        self.assertEqual(ctx_ptr["mode"], "truncated_pointer")
        self.assertIn("diff_file:", ctx_ptr["prompt_block"])
        self.assertIn("added.py", ctx_ptr["prompt_block"])

    # (c) 2-round Web Advisor self-critique + JSONL logging + planning offload
    def test_web_self_critique_two_rounds_and_jsonl_log(self) -> None:
        calls: list[dict] = []
        session_url = "chat-session://plan-01"

        def _fake_ask(prompt: str, **kwargs) -> dict:
            calls.append({"prompt": prompt, **kwargs})
            rnd = kwargs.get("round_num", 1)
            web_advisor.append_advisor_log(
                self.repo,
                {
                    "stage": kwargs.get("stage", "planning"),
                    "round": rnd,
                    "active_model": "2.5 Pro",
                    "chat_url": session_url,
                    "elapsed_sec": 1.2,
                    "status": "OK",
                    "error": "",
                },
            )
            if rnd == 1:
                return {
                    "available": True,
                    "status": "OK",
                    "text": "[FACTS_CHECK]\nok\n[PLAN]\ndraft\n[RISKS]\nnone",
                    "chat_url": session_url,
                    "active_model": "2.5 Pro",
                    "elapsed_sec": 1.2,
                    "error": "",
                }
            return {
                "available": True,
                "status": "OK",
                "text": "FINAL CONVERGED PLAN: edit app.py",
                "chat_url": session_url,
                "active_model": "2.5 Pro",
                "elapsed_sec": 1.1,
                "error": "",
            }

        with mock.patch.object(web_advisor, "ask_web", side_effect=_fake_ask):
            res = web_advisor.run_web_self_critique("Goal: add X", repo=self.repo, stage="SINGLE:planning")

        self.assertTrue(res["available"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["new_chat"])
        self.assertFalse(calls[1]["new_chat"])
        self.assertEqual(calls[1]["chat_url"], session_url)
        self.assertIn("[FACTS_CHECK]", calls[0]["prompt"])
        self.assertIn("FINAL CONVERGED PLAN", res["plan_text"])

        log_lines = web_advisor.advisor_log_path(self.repo).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(log_lines), 2)
        first = json.loads(log_lines[0])
        self.assertEqual(first["active_model"], "2.5 Pro")
        self.assertEqual(first["chat_url"], session_url)

    # (d) Bounded [ASK_WEB] discussion interception & forced convergence
    def test_ask_web_bounded_discussion_and_convergence(self) -> None:
        team_cfg = _base_cfg(
            review_policy_single="phase_end",
            web_advisor={
                "enabled": True,
                "max_discussion_rounds": 1,
                "web_self_critique_planning": False,
                "prefer_web_before_cli_escalation": False,
                "web_pre_review": False,
            },
        )
        state = {
            "goal": "test ask_web",
            "phase_mode": "single",
            "conversations": {},
            "active_human_directives": [],
            "tasks": [],
        }
        task = {
            "id": "T1",
            "title": "Design helper",
            "instructions": "Implement helper",
            "acceptance": "Works",
            "tier": "standard",
            "status": "PENDING",
            "rounds_used": 0,
        }
        args = argparse.Namespace(max_rounds=3, poll=0.01, non_interactive=True, check_interval=60)
        reports = [
            ({"run_id": "T1-r1-code", "status": "DONE", "exit_code": 0, "text": "[ASK_WEB]Which pattern?[/ASK_WEB]"}, ""),
            ({"run_id": "T1-r2-code", "status": "DONE", "exit_code": 0, "text": "[ASK_WEB]Another question?[/ASK_WEB]"}, ""),
            ({"run_id": "T1-r3-code", "status": "DONE", "exit_code": 0, "text": "Done implementing."}, ""),
        ]
        ask_calls: list[dict] = []

        def _fake_ask_web(prompt: str, **kwargs) -> dict:
            ask_calls.append({"prompt": prompt, **kwargs})
            return {
                "available": True,
                "status": "OK",
                "text": "Use simple stdlib helper.",
                "chat_url": "chat-session://t1",
                "active_model": "2.5 Pro",
                "elapsed_sec": 0.5,
                "error": "",
            }

        with (
            mock.patch.object(protocol, "load_team_config", return_value=team_cfg),
            mock.patch.object(protocol, "write_task", return_value=protocol.task_path(self.repo, "code")),
            mock.patch.object(commander, "_wait_for_report", side_effect=reports),
            mock.patch.object(web_advisor, "ask_web", side_effect=_fake_ask_web),
        ):
            status, _ = commander._run_phase_task_round_loop(
                self.repo, state, task, team_cfg, args, {}, reset_first_round=True
            )

        self.assertEqual(status, "DONE")
        # Capped at max_discussion_rounds=1 even though Code emitted [ASK_WEB] twice
        self.assertEqual(len(ask_calls), 1)
        board = protocol.board_path(self.repo).read_text(encoding="utf-8")
        self.assertIn("[WEB_ADVISOR:ASK]", board)
        self.assertIn("[WEB_ADVISOR:CONVERGE]", board)

    # (e) Rework advisor before CLI escalation + Web pre-review with light CLI review
    def test_rework_advisor_defers_escalation_and_web_pre_review_downgrades_review(self) -> None:
        team_cfg = _base_cfg(
            review_policy_single="per_task",
            web_advisor={
                "enabled": True,
                "max_discussion_rounds": 2,
                "web_self_critique_planning": False,
                "prefer_web_before_cli_escalation": True,
                "web_pre_review": True,
            },
        )
        state = {
            "goal": "test rework + pre_review",
            "phase_mode": "single",
            "conversations": {},
            "active_human_directives": [],
            "tasks": [],
        }
        task = {
            "id": "T1",
            "title": "Feature",
            "instructions": "Build feature",
            "acceptance": "Passes",
            "tier": "standard",
            "status": "PENDING",
            "rounds_used": 0,
        }
        args = argparse.Namespace(max_rounds=3, poll=0.01, non_interactive=True, check_interval=60)
        dispatched: list[tuple[str, dict]] = []

        def _fake_write_task(r: Path, role: str, payload: dict) -> Path:
            dispatched.append((role, payload))
            return protocol.task_path(r, role)

        reports = [
            ({"run_id": "T1-r1-code", "status": "DONE", "exit_code": 0, "text": "v1", "task_diff": "+a=1"}, ""),
            ({"run_id": "T1-r1-review", "status": "DONE", "exit_code": 0, "text": "VERDICT: REVISE\nFix edge case"}, ""),
            ({"run_id": "T1-r2-code", "status": "DONE", "exit_code": 0, "text": "v2", "task_diff": "+a=2"}, ""),
            ({"run_id": "T1-r2-review", "status": "DONE", "exit_code": 0, "text": "VERDICT: APPROVE\nAll good"}, ""),
        ]

        def _fake_ask_web(prompt: str, **kwargs) -> dict:
            stage = kwargs.get("stage", "")
            return {
                "available": True,
                "status": "OK",
                "text": f"Web advice for {stage}",
                "chat_url": "chat-session://rework",
                "active_model": "2.5 Pro",
                "elapsed_sec": 0.4,
                "error": "",
            }

        with (
            mock.patch.object(protocol, "load_team_config", return_value=team_cfg),
            mock.patch.object(protocol, "write_task", side_effect=_fake_write_task),
            mock.patch.object(commander, "_wait_for_report", side_effect=reports),
            mock.patch.object(web_advisor, "ask_web", side_effect=_fake_ask_web),
        ):
            status, _ = commander._run_phase_task_round_loop(
                self.repo, state, task, team_cfg, args, {}, reset_first_round=True
            )

        self.assertEqual(status, "DONE")
        code_tasks = [p for role, p in dispatched if role == "code"]
        review_tasks = [p for role, p in dispatched if role == "review"]
        self.assertEqual(len(code_tasks), 2)
        self.assertEqual(len(review_tasks), 2)
        # Round 2 code retry stayed at 'standard' (deferred escalation to 'heavy')
        self.assertEqual(code_tasks[1]["execution_profile"]["tier"], "standard")
        self.assertIn("WEB ADVISOR REWORK GUIDANCE", code_tasks[1]["prompt"])
        # Review tasks downgraded to 'light' with web pre-review findings injected
        self.assertEqual(review_tasks[0]["execution_profile"]["tier"], "light")
        self.assertIn("WEB ADVISOR PRE-REVIEW FINDINGS", review_tasks[0]["prompt"])

    # (f) Graceful continue_cli_only fallback on NEED_HUMAN_BROWSER / TIMEOUT
    def test_graceful_fallback_on_need_human_browser_and_timeout(self) -> None:
        fake_proc = mock.Mock(
            returncode=1,
            stdout=json.dumps({"status": "NEED_HUMAN_BROWSER", "error": "9222 down"}),
            stderr="",
        )
        cfg = {
            "enabled": True,
            "python_exe": __file__,  # exists on disk
            "cli_path": __file__,
            "timeout_sec": 30,
            "fallback_on_unavailable": "continue_cli_only",
        }
        with mock.patch.object(web_advisor.subprocess, "run", return_value=fake_proc):
            res = web_advisor.ask_web("hello", cfg=cfg, repo=self.repo, stage="fallback_test")
        self.assertFalse(res["available"])
        self.assertEqual(res["status"], "NEED_HUMAN_BROWSER")

        # Verify commander planning degrades gracefully without blocking
        state = {"goal": "g", "conversations": {}}
        with mock.patch.object(web_advisor, "run_web_self_critique", return_value={"available": False, "status": "TIMEOUT", "plan_text": ""}):
            plan_txt, used = commander._maybe_run_web_planning_advisor(
                self.repo, state, _base_cfg(), "goal", "recon", stage="SINGLE:planning"
            )
        self.assertFalse(used)
        self.assertEqual(plan_txt, "")
        board = protocol.board_path(self.repo).read_text(encoding="utf-8")
        self.assertIn("[WEB_ADVISOR:FALLBACK]", board)

    # (g) Refusal soft-error downgrade (never leaked to Commander or planning context)
    def test_refusal_soft_error_downgrades_silently_without_leaking_text(self) -> None:
        cfg = {
            "enabled": True,
            "python_exe": __file__,
            "cli_path": __file__,
            "timeout_sec": 240,
            "fallback_on_unavailable": "continue_cli_only",
        }
        for bad_text in (
            "I'm having a hard time fulfilling your request.",
            "i\u2019m HAVING A HARD TIME fulfilling your request right now.",
            "Sorry, I cannot assist with that.",
        ):
            self.assertIsNotNone(web_advisor.detect_soft_error(bad_text))
            fake_proc = mock.Mock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "status": "OK",
                        "text": bad_text,
                        "chat_url": "chat-session://refuse",
                        "active_model": "2.5 Pro",
                    }
                ),
                stderr="",
            )
            with (
                mock.patch.dict("os.environ", {"AGY_TEAM_DISABLE_WEB_ADVISOR": "0"}),
                mock.patch.object(web_advisor.subprocess, "run", return_value=fake_proc),
            ):
                res = web_advisor.ask_web("plan this", cfg=cfg, repo=self.repo, stage="SINGLE:planning")
            self.assertFalse(res["available"])
            self.assertEqual(res["status"], "SOFT_ERROR")
            self.assertEqual(res["text"], "")

        # Commander planning must receive empty string and never leak refusal text
        state = {"goal": "g", "conversations": {}}
        with mock.patch.object(web_advisor.subprocess, "run", return_value=mock.Mock(
            returncode=0,
            stdout=json.dumps({
                "status": "OK",
                "text": "I'm having a hard time fulfilling your request.",
                "active_model": "2.5 Pro",
            }),
            stderr="",
        )):
            plan_txt, used = commander._maybe_run_web_planning_advisor(
                self.repo, state, {"web_advisor": cfg}, "goal", "recon", stage="SINGLE:planning"
            )
        self.assertFalse(used)
        self.assertEqual(plan_txt, "")
        board = protocol.board_path(self.repo).read_text(encoding="utf-8")
        self.assertNotIn("hard time fulfilling", board.lower())
        self.assertIn("[WEB_ADVISOR:FALLBACK]", board)

    # (h) Tiered hard timeouts + model_priority passthrough across stages
    def test_tiered_timeouts_and_model_priority_passthrough(self) -> None:
        cfg = protocol.load_team_config(None)
        adv = web_advisor.resolve_web_advisor_config(cfg)
        self.assertEqual(web_advisor.resolve_stage_timeout(adv, stage="SINGLE:planning"), 240)
        self.assertEqual(web_advisor.resolve_stage_timeout(adv, stage="T1:pre_review"), 240)
        self.assertEqual(web_advisor.resolve_stage_timeout(adv, stage="FINAL_VERIFY-r1"), 240)
        self.assertEqual(web_advisor.resolve_stage_timeout(adv, stage="T1:ask_web"), 150)
        self.assertEqual(web_advisor.resolve_stage_timeout(adv, stage="T1:revise"), 150)
        self.assertEqual(web_advisor.resolve_stage_timeout(adv, stage="T1:code_error"), 150)
        self.assertEqual(web_advisor.resolve_stage_timeout(adv, stage="pre_escalation"), 150)

        custom_cfg = {
            "enabled": True,
            "python_exe": __file__,
            "cli_path": __file__,
            "timeout_sec": 240,
            "stage_timeouts_sec": {
                "plan": 250,
                "pre_review": 230,
                "ask_web": 120,
                "pre_escalation": 130,
            },
            "model_priority": ["Thinking", "Pro"],
        }
        seen_cmds: list[tuple[list[str], int]] = []

        def _capture_run(cmd, **kwargs):
            seen_cmds.append((list(cmd), int(kwargs.get("timeout", 0))))
            return mock.Mock(
                returncode=0,
                stdout=json.dumps({"status": "OK", "text": "ok", "active_model": "2.5 Thinking"}),
                stderr="",
            )

        with (
            mock.patch.dict("os.environ", {"AGY_TEAM_DISABLE_WEB_ADVISOR": "0"}),
            mock.patch.object(web_advisor.subprocess, "run", side_effect=_capture_run),
        ):
            for stg in ("SINGLE:planning", "T1:pre_review", "T1:ask_web", "T1:revise"):
                r = web_advisor.ask_web("hi", cfg=custom_cfg, repo=self.repo, stage=stg)
                self.assertTrue(r["available"])

        expected_timeouts = [250, 230, 120, 130]
        for (cmd, proc_to), exp in zip(seen_cmds, expected_timeouts):
            self.assertEqual(cmd[cmd.index("--timeout-sec") + 1], str(exp))
            self.assertEqual(proc_to, exp + 15)
            self.assertEqual(cmd[cmd.index("--model-priority") + 1], "Thinking,Pro")

        # Verify Commander helpers pass tiered timeouts through
        state = {"goal": "g", "conversations": {}}
        task = {"id": "T1", "title": "t"}
        with mock.patch.object(web_advisor, "run_web_self_critique", return_value={"available": False, "status": "TIMEOUT"}) as m_plan:
            commander._maybe_run_web_planning_advisor(self.repo, state, cfg, "g", "r", stage="SINGLE:planning")
            self.assertEqual(m_plan.call_args.kwargs["timeout_sec"], 240)
        with mock.patch.object(web_advisor, "ask_web", return_value={"available": False, "status": "TIMEOUT"}) as m_pre:
            commander._maybe_run_web_pre_review(self.repo, state, cfg, "t", "req", "diff", stage="T1:pre_review")
            self.assertEqual(m_pre.call_args.kwargs["timeout_sec"], 240)
        with mock.patch.object(web_advisor, "ask_web", return_value={"available": False, "status": "TIMEOUT"}) as m_rew:
            commander._maybe_run_web_rework_advisor(self.repo, state, task, cfg, "err", None, stage="T1:revise")
            self.assertEqual(m_rew.call_args.kwargs["timeout_sec"], 150)

    # (i) web_advisor CDP fast-probe offline degrade (skips subprocess spawn)
    def test_web_advisor_cdp_fast_probe_offline_degrades_without_spawn(self) -> None:
        cfg = {
            "enabled": True,
            "python_exe": __file__,
            "cli_path": __file__,
            "cdp_url": "http://127.0.0.1:9222",
            "cdp_fast_probe": True,
            "cdp_probe_timeout_sec": 0.1,
            "connect_retries": 1,
            "connect_backoff_sec": 0.01,
        }
        with (
            mock.patch.dict("os.environ", {"AGY_TEAM_DISABLE_WEB_ADVISOR": "0"}),
            mock.patch.object(web_advisor, "probe_cdp_port", return_value=(False, "ConnectionRefusedError: down")),
            mock.patch.object(web_advisor.subprocess, "run") as m_run,
        ):
            h = web_advisor.check_health(cfg, repo=self.repo)
            r = web_advisor.ask_web("hello", cfg=cfg, repo=self.repo, stage="plan")
        m_run.assert_not_called()
        self.assertFalse(h["available"])
        self.assertEqual(h["status"], "NEED_HUMAN_BROWSER")
        self.assertFalse(r["available"])
        self.assertEqual(r["status"], "NEED_HUMAN_BROWSER")

    # (j) WarmStreamSession cold-start retry, reconnect, state reset, and 429 guard
    def test_warm_stream_session_cold_start_retry_reconnect_and_state_reset(self) -> None:
        import agy_runner

        sess = agy_runner.WarmStreamSession(
            cwd=self.repo,
            role="code",
            mode="accept-edits",
            model="gemini-4-neon-high",
            effort="high",
            connect_retries=2,
            connect_backoff_sec=0.01,
            connect_backoff_max_sec=0.02,
            print_progress=False,
        )
        sess.conversation_id = "stale-conv"
        sess.turns_completed = 5
        sess.context_tokens = 12345
        sess.close()
        self.assertIsNone(sess.conversation_id)
        self.assertEqual(sess.turns_completed, 0)
        self.assertEqual(sess.context_tokens, 0)

        # Transient disconnect before result triggers reconnect and succeeds without legacy fallback
        calls = {"n": 0}

        def _fake_ensure():
            sess._proc = mock.Mock(poll=lambda: None, stdin=mock.Mock(write=lambda _: None, flush=lambda: None))
            sess._stdout_queue = mock.Mock()

        def _fake_await(timeout_sec, idle_timeout_sec):
            calls["n"] += 1
            if calls["n"] == 1:
                raise agy_runner._WarmSessionFailure("warm_broken_pipe: BrokenPipeError")
            sess.conversation_id = "conv-reconnected"
            return ({"status": "SUCCESS", "conversation_id": "conv-reconnected", "usage": {"input_tokens": 10, "output_tokens": 5}}, "reconnected ok")

        with (
            mock.patch.object(sess, "_ensure_session", side_effect=_fake_ensure),
            mock.patch.object(sess, "_await_result", side_effect=_fake_await),
            mock.patch.object(sess, "_terminate_proc"),
            mock.patch.object(agy_runner, "run_agy") as m_legacy,
        ):
            res = sess.run_turn("hello")
        m_legacy.assert_not_called()
        self.assertEqual(res[0], 0)
        self.assertEqual(res[1], "reconnected ok")
        self.assertEqual(sess.reconnect_count, 1)

        # 429 quota error must never retry or fall back to legacy run_agy
        calls["n"] = 0
        with (
            mock.patch.object(sess, "_ensure_session", side_effect=_fake_ensure),
            mock.patch.object(sess, "_await_result", side_effect=agy_runner._WarmSessionFailure("warm_result_429_quota")),
            mock.patch.object(sess, "_terminate_proc"),
            mock.patch.object(agy_runner, "run_agy") as m_legacy2,
        ):
            res_429 = sess.run_turn("hello")
        m_legacy2.assert_not_called()
        self.assertEqual(res_429[0], 429)
        self.assertEqual(sess.rate_limit_skip_count, 1)

    # (k) BUDGET_GUARD downgrade to eco, hard-stop circuit breaker, and approve override
    def test_budget_guard_downgrade_eco_and_circuit_breaker(self) -> None:
        self.assertIn("eco", protocol.VALID_PRESETS)
        eco_cfg = protocol.load_team_config(None, preset="eco")
        prof = protocol.resolve_task_profile(eco_cfg, "review", tier="light", round_num=1)
        self.assertTrue(prof["model"].startswith("gemini-helium-"))

        cfg = _base_cfg(
            active_preset="auto",
            budget_guards={
                "max_recorded_est_5h_usd": 1.0,
                "max_recorded_est_7d_usd": 10.0,
                "on_exceed": "downgrade_eco",
                "downgrade_preset": "eco",
                "hard_stop_multiplier": 1.5,
            },
        )
        state = {"goal": "g", "preset": "auto", "status": "RUNNING"}
        args = argparse.Namespace(non_interactive=True, poll=0.01)

        fake_summary_soft = {"windows": {"5h": {"totals": {"estimated_usd": 1.2}}, "7d": {"totals": {"estimated_usd": 1.2}}}}
        with mock.patch.object(commander.usage_report, "summarize_recorded_windows", return_value=fake_summary_soft):
            blocked, _ = commander._check_budget_guard(self.repo, cfg, state, args)
        self.assertFalse(blocked)
        self.assertEqual(cfg["active_preset"], "eco")
        self.assertEqual(state["preset"], "eco")
        self.assertEqual(state["budget_guard_state"]["action"], "downgraded:auto->eco")

        # Hard breach (> 1.5x) escalates to NEED_HUMAN circuit breaker
        fake_summary_hard = {"windows": {"5h": {"totals": {"estimated_usd": 2.0}}, "7d": {"totals": {"estimated_usd": 2.0}}}}
        with (
            mock.patch.object(commander.usage_report, "summarize_recorded_windows", return_value=fake_summary_hard),
            mock.patch.object(commander, "trigger_need_human", return_value="APPROVE") as m_nh,
        ):
            blocked2, _ = commander._check_budget_guard(self.repo, cfg, state, args)
        self.assertFalse(blocked2)
        m_nh.assert_called_once()
        self.assertEqual(m_nh.call_args.kwargs["gate"], "BUDGET_GUARD")
        self.assertTrue(state["budget_guard_state"]["approved_override"])

        # Same spend after APPROVE does not re-trigger infinite pause loop
        with (
            mock.patch.object(commander.usage_report, "summarize_recorded_windows", return_value=fake_summary_hard),
            mock.patch.object(commander, "trigger_need_human") as m_nh2,
        ):
            blocked3, _ = commander._check_budget_guard(self.repo, cfg, state, args)
        self.assertFalse(blocked3)
        m_nh2.assert_not_called()

    # (l) Concurrent atomic HANDOFF.md & state.json writes
    def test_concurrent_handoff_and_state_atomic_writes(self) -> None:
        import concurrent.futures

        def _append(idx: int) -> None:
            protocol.append_handoff(self.repo, f"## Section {idx}\nbody-{idx}")

        def _save(idx: int) -> None:
            protocol.save_state(self.repo, {"status": "RUNNING", "seq": idx})

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_append, i) for i in range(12)] + [pool.submit(_save, i) for i in range(12)]
            for f in futs:
                f.result()

        handoff = protocol.handoff_path(self.repo).read_text(encoding="utf-8")
        for i in range(12):
            self.assertIn(f"## Section {i}", handoff)
        loaded_state = protocol.load_state(self.repo)
        self.assertEqual(loaded_state["status"], "RUNNING")
        self.assertIsInstance(loaded_state["seq"], int)

    # (m) wait_event.py stale heartbeat timeout (125) and dead PID detection (126)
    def test_wait_event_stale_timeout_and_dead_pid_detection(self) -> None:
        import subprocess, sys

        wait_script = Path(__file__).resolve().parent / "wait_event.py"
        protocol.save_state(
            self.repo,
            {
                "status": "RUNNING",
                "gate": "",
                "updated_at": "2026-12-25T00:00:00+00:00",
                "commander_pid": 999999,
            },
        )
        # 1. Stale timeout triggers exit 125 with STATUS: STALLED
        p_stale = subprocess.run(
            [sys.executable, str(wait_script), "--repo", str(self.repo), "--poll", "0.05", "--stale-timeout", "0.18"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(p_stale.returncode, 125, p_stale.stdout + p_stale.stderr)
        self.assertIn("STATUS: STALLED", p_stale.stdout)

        # 2. Dead PID triggers exit 126 with STATUS: PROCESS_EXITED
        p_dead = subprocess.run(
            [sys.executable, str(wait_script), "--repo", str(self.repo), "--poll", "0.05", "--pid", "999999"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(p_dead.returncode, 126, p_dead.stdout + p_dead.stderr)
        self.assertIn("STATUS: PROCESS_EXITED", p_dead.stdout)

    # (n) Strict FINAL_VERIFY verdict parsing blocks noisy/contradictory APPROVE
    def test_parse_review_verdict_strict_prevents_false_approve(self) -> None:
        self.assertEqual(commander.parse_review_verdict("I cannot APPROVE this yet.", strict=True)[0], "REVISE")
        self.assertEqual(commander.parse_review_verdict("I cannot APPROVE this yet.", strict=False)[0], "REVISE")
        noisy_code = "Here is an old log:\n```\nVERDICT: APPROVE\n```\nVERDICT: REVISE\nFix bug."
        self.assertEqual(commander.parse_review_verdict(noisy_code, strict=True)[0], "REVISE")
        contradictory = "VERDICT: APPROVE\nActually wait.\nVERDICT: NEED_HUMAN\nRisk found."
        self.assertEqual(commander.parse_review_verdict(contradictory, strict=True)[0], "NEED_HUMAN")
        clean_approve = "Summary ok.\nVERDICT: APPROVE\nAll checks green."
        self.assertEqual(commander.parse_review_verdict(clean_approve, strict=True)[0], "APPROVE")
        self.assertEqual(commander.parse_review_verdict(json.dumps({"verdict": "APPROVE", "feedback": "ok"}), strict=True)[0], "APPROVE")
        # Code block ONLY containing VERDICT: APPROVE must NOT pass strict mode
        fenced_only = "Logs:\n```\nVERDICT: APPROVE\n```\n"
        self.assertEqual(commander.parse_review_verdict(fenced_only, strict=True)[0], "REVISE")

    # (o) Production config passthrough for WarmStreamSession connect_retries / backoff
    def test_production_connect_retries_passthrough_from_config(self) -> None:
        base_cfg = protocol.load_team_config(None)
        base_sess = protocol.session_settings(base_cfg)
        self.assertEqual(base_sess["connect_retries"], 2)
        self.assertAlmostEqual(base_sess["connect_backoff_sec"], 0.2)

        override_cfg = _base_cfg(
            session_mode="stream_json",
            stream_json_connect_retries=3,
            stream_json_connect_backoff_sec=0.5,
        )
        ov_sess = protocol.session_settings(override_cfg)
        self.assertEqual(ov_sess["connect_retries"], 3)
        self.assertAlmostEqual(ov_sess["connect_backoff_sec"], 0.5)

        fake_instance = mock.Mock()
        fake_instance.run_turn.return_value = (0, "ok", "conv-1", "")
        key = (str(self.repo.resolve()), "planner")
        commander._COMMANDER_WARM_SESSIONS.pop(key, None)
        try:
            with (
                mock.patch.object(protocol, "load_team_config", return_value=override_cfg),
                mock.patch.object(commander, "WarmStreamSession", return_value=fake_instance) as m_cls,
            ):
                commander._run_commander_agent(
                    self.repo,
                    "plan it",
                    role_key="planner",
                    mode="plan",
                    model="gemini-4-neon-medium",
                    effort="medium",
                )
            m_cls.assert_called_once()
            self.assertEqual(m_cls.call_args.kwargs["connect_retries"], 3)
            self.assertAlmostEqual(m_cls.call_args.kwargs["connect_backoff_sec"], 0.5)
        finally:
            commander._COMMANDER_WARM_SESSIONS.pop(key, None)

    # (p) Incremental hygiene_gate + anti-bloat prompt constraints & veto routing
    def test_hygiene_gate_changed_only_catches_new_issues_and_ignores_legacy(self) -> None:
        import subprocess

        repo_sub = self.repo / "hg_repo"
        repo_sub.mkdir()
        subprocess.run(["git", "-C", str(repo_sub), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo_sub), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo_sub), "config", "user.name", "t"], check=True, capture_output=True)
        (repo_sub / "legacy.py").write_text("import os\n\ndef _never_called():\n    return 1\n", encoding="utf-8")
        (repo_sub / "clean.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_sub), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo_sub), "commit", "-m", "init"], check=True, capture_output=True)

        # No changed .py files -> silent skip even though legacy.py has unused import
        res_clean = worker.run_hygiene_gate(repo_sub, {"hygiene_gate": {"enabled": True}})
        self.assertTrue(res_clean["passed"])
        self.assertFalse(res_clean["ran"])
        self.assertEqual(res_clean["skipped_reason"], "no_changed_py_files")

        # Edit clean.py with an unused import (F401) and leave legacy.py untouched
        (repo_sub / "clean.py").write_text("import sys\n\ndef add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        res_hit = worker.run_hygiene_gate(repo_sub, None)
        self.assertTrue(res_hit["ran"])
        self.assertFalse(res_hit["passed"])
        self.assertEqual(res_hit["files"], ["clean.py"])
        self.assertNotIn("legacy.py", json.dumps(res_hit))
        ruff_check = next(c for c in res_hit["checks"] if c["tool"] == "ruff")
        self.assertEqual(ruff_check["status"], "failed")
        self.assertIn("F401", ruff_check["error_excerpt"])

    def test_hygiene_gate_skips_non_git_disabled_and_missing_tools(self) -> None:
        # Non-git repo
        res_nongit = worker.run_hygiene_gate(self.repo, None)
        self.assertTrue(res_nongit["passed"])
        self.assertFalse(res_nongit["ran"])
        self.assertEqual(res_nongit["skipped_reason"], "not_git_repo")

        # Disabled config
        res_off = worker.run_hygiene_gate(self.repo, {"hygiene_gate": {"enabled": False}})
        self.assertTrue(res_off["passed"])
        self.assertFalse(res_off["ran"])
        self.assertEqual(res_off["skipped_reason"], "disabled")

        # Git repo with changed .py file, but both tools missing
        import subprocess

        repo_sub = self.repo / "hg_missing"
        repo_sub.mkdir()
        subprocess.run(["git", "-C", str(repo_sub), "init"], check=True, capture_output=True)
        (repo_sub / "a.py").write_text("import os\n", encoding="utf-8")
        with (
            mock.patch.object(worker.shutil, "which", return_value=None),
            mock.patch.object(worker.importlib.util, "find_spec", return_value=None),
        ):
            res_missing = worker.run_hygiene_gate(repo_sub, {})
        self.assertTrue(res_missing["passed"])
        self.assertFalse(res_missing["ran"])
        self.assertEqual(res_missing["skipped_reason"], "tools_missing")

    def test_hygiene_gate_python_m_fallback_and_config_defaults(self) -> None:
        import subprocess
        import sys

        cfg = protocol.load_team_config(None)
        hg = protocol.hygiene_gate_settings(cfg)
        self.assertTrue(hg["enabled"])
        self.assertTrue(hg["changed_files_only"])
        self.assertEqual(hg["ruff_select"], "F,SIM")
        self.assertEqual(hg["vulture_min_confidence"], 80)

        # Missing key falls back cleanly (backward compatibility)
        hg_empty = protocol.hygiene_gate_settings({})
        self.assertTrue(hg_empty["enabled"])
        self.assertTrue(hg_empty["changed_files_only"])

        repo_sub = self.repo / "hg_fallback"
        repo_sub.mkdir()
        subprocess.run(["git", "-C", str(repo_sub), "init"], check=True, capture_output=True)
        (repo_sub / "bad.py").write_text("import json\nx = 1\n", encoding="utf-8")

        with mock.patch.object(worker.shutil, "which", return_value=None):
            cmd, mode = worker.resolve_hygiene_tool_cmd("ruff")
            self.assertEqual(mode, "python -m")
            self.assertEqual(cmd, [sys.executable, "-m", "ruff"])
            res = worker.run_hygiene_gate(repo_sub, cfg)
        self.assertTrue(res["ran"])
        self.assertFalse(res["passed"])
        for chk in res["checks"]:
            if chk["status"] != "skipped_missing":
                self.assertEqual(chk["resolution"], "python -m")

    def test_anti_bloat_prompt_templates_and_hygiene_fail_routes_back_to_code(self) -> None:
        self.assertLessEqual(len(commander.CODE_ANTI_BLOAT_POLICY.splitlines()), 4)
        task = {"id": "T1", "title": "Widget", "instructions": "Update widget", "acceptance": "Works"}
        code_a = commander.build_code_prompt_parts(self.repo, task, 1, "", [], run_id="r1", timestamp="2026-01-01T00:00:00+00:00")
        code_b = commander.build_code_prompt_parts(self.repo, task, 2, "fb", [], run_id="r2", timestamp="2026-01-02T00:00:00+00:00")
        self.assertEqual(code_a["STATIC_PREFIX"], code_b["STATIC_PREFIX"])
        self.assertIn("ANTI-BLOAT POLICY", code_a["STATIC_PREFIX"])

        hygiene_fail = {
            "enabled": True,
            "ran": True,
            "passed": False,
            "failed_count": 1,
            "files": ["widget.py"],
            "checks": [
                {
                    "tool": "ruff",
                    "status": "failed",
                    "resolution": "python -m",
                    "exit_code": 1,
                    "error_excerpt": "widget.py:1:8: F401 `os` imported but unused",
                }
            ],
        }
        rev = commander.build_review_prompt_parts(
            self.repo,
            task,
            1,
            {"text": "done", "diff_stat": "widget.py | 1 +", "hygiene_result": hygiene_fail},
            [],
            run_id="rev-1",
            timestamp="2026-01-01T00:00:00+00:00",
        )
        self.assertIn("REJECT", rev["STATIC_PREFIX"])
        self.assertIn("VERDICT: REVISE", rev["STATIC_PREFIX"])
        self.assertIn("TRUSTED PYTHON HYGIENE RECEIPT", rev["VOLATILE_SUFFIX"])
        self.assertIn("F401", rev["VOLATILE_SUFFIX"])

        # Verify Commander routes hygiene failure back to Code on round 1 without calling Review
        repo_loop = self.repo / "hg_loop"
        protocol.ensure_team_layout(repo_loop)
        team_cfg = _base_cfg(review_policy_single="per_task", web_advisor={"enabled": False})
        state = {"goal": "test", "phase_mode": "single", "conversations": {}, "active_human_directives": [], "tasks": []}
        loop_task = {"id": "T1", "title": "Widget", "instructions": "Edit", "acceptance": "Ok", "tier": "standard", "status": "PENDING", "rounds_used": 0}
        args = argparse.Namespace(max_rounds=2, poll=0.01, non_interactive=True, check_interval=60)
        code_r1 = {"run_id": "T1-r1-code", "status": "DONE", "exit_code": 0, "text": "r1", "hygiene_result": hygiene_fail, "files_changed": ["widget.py"]}
        code_r2 = {"run_id": "T1-r2-code", "status": "DONE", "exit_code": 0, "text": "r2", "hygiene_result": {"enabled": True, "ran": True, "passed": True, "failed_count": 0, "files": ["widget.py"], "checks": []}, "files_changed": ["widget.py"]}
        rev_r2 = {"run_id": "T1-r2-review", "status": "DONE", "exit_code": 0, "text": "VERDICT: APPROVE\nClean."}
        dispatched: list[tuple[str, str]] = []

        def _fake_write(r: Path, role: str, payload: dict) -> Path:
            dispatched.append((role, payload["run_id"]))
            return protocol.task_path(r, role)

        with (
            mock.patch.object(protocol, "load_team_config", return_value=team_cfg),
            mock.patch.object(protocol, "write_task", side_effect=_fake_write),
            mock.patch.object(commander, "_wait_for_report", side_effect=[(code_r1, ""), (code_r2, ""), (rev_r2, "")]),
        ):
            status, _ = commander._run_phase_task_round_loop(repo_loop, state, loop_task, team_cfg, args, {}, reset_first_round=True)
        self.assertEqual(status, "DONE")
        self.assertEqual(dispatched, [("code", "T1-r1-code"), ("code", "T1-r2-code"), ("review", "T1-r2-review")])

    def test_web_advisor_error_excerpt_preserves_head_and_last_8_lines(self) -> None:
        head_warn = "No matching highest-tier model option found (current='Neon', priority=['pro', 'thinking']); continuing."
        filler = "\n".join(f"  File 'mod_{i}.py', line {i}, in frame_{i}" for i in range(12))
        tail_lines = [
            "Traceback (most recent call last):",
            "  File 'cli.py', line 330, in <module>",
            "    raise SystemExit(main())",
            "  File 'cli.py', line 150, in _emit_json",
            "    print(json.dumps(payload, ensure_ascii=False))",
            "  File 'cp1252.py', line 19, in encode",
            "    return codecs.charmap_encode(input,self.errors,encoding_table)[0]",
            "UnicodeEncodeError: 'gbk' codec can't encode character '\\u2705' in position 20",
        ]
        stderr_blob = head_warn + "\n" + filler + "\n" + "\n".join(tail_lines)
        excerpt = web_advisor._format_error_excerpt(stderr_blob)
        self.assertIn("No matching highest-tier model option found", excerpt)
        self.assertIn("...", excerpt)
        for line in tail_lines:
            self.assertIn(line, excerpt)

        # Also verify ask_web writes the head + tail traceback into web_advisor.jsonl
        fake_py = self.repo / "fake_python.exe"
        fake_cli = self.repo / "fake_cli.py"
        fake_py.write_bytes(b"")
        fake_cli.write_text("", encoding="utf-8")
        proc = mock.Mock(returncode=1, stdout="", stderr=stderr_blob)
        with mock.patch.object(web_advisor.subprocess, "run", return_value=proc) as run_mock:
            res = web_advisor.ask_web(
                "diagnose",
                cfg={
                    "enabled": True,
                    "python_exe": str(fake_py),
                    "cli_path": str(fake_cli),
                    "cdp_fast_probe": False,
                },
                repo=self.repo,
                stage="FINAL_VERIFY-r1",
            )
        self.assertFalse(res["available"])
        self.assertEqual(run_mock.call_args.kwargs["env"]["PYTHONUTF8"], "1")
        logged = json.loads(web_advisor.advisor_log_path(self.repo).read_text(encoding="utf-8").splitlines()[-1])
        self.assertIn("No matching highest-tier model option found", logged["error"])
        self.assertIn("UnicodeEncodeError: 'gbk' codec can't encode", logged["error"])

    def test_commander_terminal_live_status_updates_for_done_and_aborted(self) -> None:
        # DONE path
        done_repo = self.repo / "term_done"
        protocol.ensure_team_layout(done_repo)
        done_state = {
            "run_id": "run-done",
            "goal": "ship it",
            "status": "RUNNING",
            "phase_mode": "single",
            "tasks": [],
        }
        protocol.update_live_status(
            done_repo,
            task_id="FINAL_VERIFY",
            role="review",
            human_action="等待任务",
        )
        with (
            mock.patch.object(commander, "_play_completion_chime"),
            mock.patch.object(commander, "_get_repo_diff_summary", return_value=""),
        ):
            rc = commander._finalize_delivery(
                done_repo, done_state, {"verdict": "APPROVE", "rounds": 1, "text": "ok"}, ""
            )
        self.assertEqual(rc, 0)
        done_live = protocol.read_live_status(done_repo)
        self.assertEqual(done_live["task_id"], "DONE")
        self.assertIn("DONE", done_live["human_action"])
        done_board = protocol.board_path(done_repo).read_text(encoding="utf-8")
        self.assertIn("已完成（DONE）", done_board)
        self.assertNotIn("FINAL_VERIFY（-）", done_board.split("- [", 1)[0])

        # ABORTED path via inbox_human.md
        abort_repo = self.repo / "term_abort"
        protocol.ensure_team_layout(abort_repo)
        abort_state = {
            "run_id": "run-abort",
            "goal": "stop it",
            "status": "RUNNING",
            "phase_mode": "single",
            "human_notes": [],
        }
        protocol.inbox_path(abort_repo).write_text("ABORT\nstop now", encoding="utf-8")
        res = commander.poll_inbox_human(abort_repo, abort_state, non_interactive=True, poll=0.01)
        self.assertEqual(res, "ABORT")
        abort_live = protocol.read_live_status(abort_repo)
        self.assertEqual(abort_live["task_id"], "ABORTED")
        self.assertIn("ABORTED", abort_live["human_action"])
        abort_board = protocol.board_path(abort_repo).read_text(encoding="utf-8")
        self.assertIn("已中止（ABORTED）", abort_board)


if __name__ == "__main__":
    unittest.main()
