"""Stdio JSON-RPC 2.0 protocol tests for D:\\agy-team\\mcp_server.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

TEAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEAM_DIR))

import protocol  # noqa: E402
import contextlib

SERVER_SCRIPT = TEAM_DIR / "mcp_server.py"
EXPECTED_TOOLS = {
    "team_status",
    "team_read_board",
    "team_send_human_note",
    "team_launch_command",
    "team_start",
    "team_get_final_report",
    "team_get_blueprint",
}

MOCK_BG_AGY = textwrap.dedent(
    """\
    import json, os, sys
    from pathlib import Path

    def get_opt(args, flag, default=""):
        if flag in args:
            i = args.index(flag)
            if i + 1 < len(args):
                return args[i + 1]
        return default

    def emit(cid, text):
        print(json.dumps({"event": "init", "conversation_id": cid, "init": {}}), flush=True)
        print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": text}}), flush=True)

    prompt = get_opt(sys.argv[1:], "-p", "")
    if "You are the Commander planner." in prompt:
        emit("conv-bg-plan", json.dumps({"tasks": [{"id": "T1", "title": "Build calc", "instructions": "Create calc.py", "acceptance": "Works"}]}))
    elif "You are the read-only Reviewer" in prompt:
        emit("conv-bg-rev", "VERDICT: APPROVE\\nAll good.\\n")
    else:
        (Path(os.getcwd()) / "calc.py").write_text("def add(a,b): return a+b\\n", encoding="utf-8")
        emit("conv-bg-code", "Created calc.py.\\n")
    """
)


class StdioMcpClient:
    def __init__(self, env: dict[str, str] | None = None) -> None:
        self._next_id = 1
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER_SCRIPT)],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def send_raw(self, raw_line: str) -> dict:
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        self.proc.stdin.write((raw_line + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        resp_bytes = self.proc.stdout.readline()
        if not resp_bytes:
            stderr_out = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
            raise AssertionError(f"MCP server closed stdout unexpectedly. stderr={stderr_out}")
        return json.loads(resp_bytes.decode("utf-8"))

    def request(self, method: str, params: dict | None = None) -> dict:
        msg_id = self._next_id
        self._next_id += 1
        payload: dict = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            payload["params"] = params
        resp = self.send_raw(json.dumps(payload, ensure_ascii=False))
        assert resp.get("id") == msg_id, f"Mismatched id: expected {msg_id}, got {resp}"
        return resp

    def notify(self, method: str, params: dict | None = None) -> None:
        assert self.proc.stdin is not None
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def close(self) -> tuple[int, str]:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        stderr_data = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
        if self.proc.stdout is not None:
            extra = self.proc.stdout.read().decode("utf-8", errors="replace")
            if extra.strip():
                raise AssertionError(f"Unexpected trailing stdout data: {extra!r}")
            self.proc.stdout.close()
        if self.proc.stderr is not None:
            self.proc.stderr.close()
        rc = self.proc.wait(timeout=5)
        return rc, stderr_data


class AgyTeamMcpTests(unittest.TestCase):
    def _seed_team_repo(self, repo: Path) -> None:
        (repo / ".git").mkdir()
        protocol.ensure_team_layout(repo)
        protocol.save_state(
            repo,
            {
                "goal": "Implement MCP bridge",
                "status": "NEED_HUMAN",
                "max_rounds": 3,
                "current_task_index": 1,
                "need_human_reason": "Max rounds exceeded on T2",
                "tasks": [
                    {"id": "T1", "title": "Init", "status": "DONE", "rounds_used": 1},
                    {"id": "T2", "title": "Wire server", "status": "PENDING", "rounds_used": 3},
                ],
                "updated_at": "2026-12-20T05:00:00+00:00",
            },
        )
        protocol.write_task(
            repo,
            "code",
            {"task_id": "T1", "run_id": "T1-r1-code", "role": "code", "round": 1},
        )
        protocol.write_report(
            repo,
            "code",
            {"task_id": "T1", "run_id": "T1-r1-code", "role": "code", "round": 1, "status": "DONE"},
        )
        board_lines = [f"- line {i:03d}" for i in range(1, 151)]
        protocol.atomic_write_text(protocol.board_path(repo), "\n".join(board_lines) + "\n")

    def test_mcp_lifecycle_and_four_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._seed_team_repo(repo)

            client = StdioMcpClient()
            try:
                init_resp = client.request(
                    "initialize",
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "1.0"},
                    },
                )
                self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agy-team")
                self.assertIn("tools", init_resp["result"]["capabilities"])

                client.notify("notifications/initialized")

                list_resp = client.request("tools/list")
                tools = list_resp["result"]["tools"]
                names = {t["name"] for t in tools}
                self.assertEqual(names, EXPECTED_TOOLS)
                for tool in tools:
                    self.assertIn("inputSchema", tool)
                    self.assertIn("annotations", tool)

                # 1. team_status
                status_resp = client.request(
                    "tools/call",
                    {"name": "team_status", "arguments": {"repo": str(repo)}},
                )
                self.assertFalse(status_resp["result"]["isError"])
                status_data = json.loads(status_resp["result"]["content"][0]["text"])
                self.assertEqual(status_data["status"], "NEED_HUMAN")
                self.assertTrue(status_data["need_human"])
                self.assertEqual(status_data["progress"]["completed"], 1)
                self.assertEqual(status_data["progress"]["total"], 2)
                self.assertEqual(status_data["progress"]["current_task_id"], "T2")
                self.assertEqual(status_data["progress"]["current_round"], 3)
                self.assertEqual(status_data["roles"]["code"]["status"], "DONE")
                self.assertEqual(status_data["roles"]["review"]["status"], "IDLE")
                self.assertFalse(status_data["pending_human_inbox"])

                # 2. team_read_board (clamped from 200 -> 120)
                board_resp = client.request(
                    "tools/call",
                    {"name": "team_read_board", "arguments": {"repo": str(repo), "tail_lines": 200}},
                )
                self.assertFalse(board_resp["result"]["isError"])
                board_text = board_resp["result"]["content"][0]["text"]
                self.assertIn("last 120/150 lines (max=120)", board_text)
                self.assertIn("- line 150", board_text)
                self.assertNotIn("- line 001", board_text)
                self.assertIn("- line 031", board_text)
                self.assertNotIn("- line 030", board_text)

                # 3. team_send_human_note (append atomically)
                note1 = "RESUME: focus on unit tests"
                note2 = "EXTRA: check edge cases"
                for note in (note1, note2):
                    send_resp = client.request(
                        "tools/call",
                        {"name": "team_send_human_note", "arguments": {"repo": str(repo), "message": note}},
                    )
                    self.assertFalse(send_resp["result"]["isError"])
                    send_data = json.loads(send_resp["result"]["content"][0]["text"])
                    self.assertTrue(send_data["ok"])

                inbox_text = protocol.inbox_path(repo).read_text(encoding="utf-8")
                self.assertIn(note1, inbox_text)
                self.assertIn(note2, inbox_text)

                # 4. team_launch_command (escaped, not executed)
                launch_resp = client.request(
                    "tools/call",
                    {
                        "name": "team_launch_command",
                        "arguments": {
                            "repo": str(repo),
                            "goal": "Fix O'Brien's bug",
                            "commander_model": "pro",
                            "code_model": "flash",
                            "review_model": "pro",
                            "effort": "high",
                            "preset": "economy",
                            "phase_mode": "blueprint",
                            "resume_run": True,
                        },
                    },
                )
                self.assertFalse(launch_resp["result"]["isError"])
                launch_data = json.loads(launch_resp["result"]["content"][0]["text"])
                self.assertFalse(launch_data["executed"])
                self.assertEqual(launch_data["preset"], "economy")
                self.assertEqual(launch_data["phase_mode"], "blueprint")
                self.assertTrue(launch_data["resume_run"])
                cmd = launch_data["command"]
                self.assertIn("start_team.ps1", cmd)
                self.assertIn("O''Brien''s", cmd)
                self.assertIn("-Preset 'economy'", cmd)
                self.assertIn("-PhaseMode 'blueprint'", cmd)
                self.assertIn("-ResumeRun", cmd)
                self.assertIn("-CommanderModel 'pro'", cmd)
                self.assertIn("-CodeModel 'flash'", cmd)
                self.assertIn("-ReviewModel 'pro'", cmd)
                self.assertIn("-Effort 'high'", cmd)

                # 5. team_get_final_report (not ready -> status + last 15 board lines)
                pending_rep = client.request(
                    "tools/call",
                    {"name": "team_get_final_report", "arguments": {"repo": str(repo)}},
                )
                self.assertFalse(pending_rep["result"]["isError"])
                pending_data = json.loads(pending_rep["result"]["content"][0]["text"])
                self.assertFalse(pending_data["ready"])
                self.assertEqual(pending_data["status"]["status"], "NEED_HUMAN")
                self.assertEqual(len(pending_data["board_tail"]), 15)
                self.assertEqual(pending_data["board_tail"][-1], "- line 150")

                # 5b. team_get_final_report (exists, truncated at 200 lines)
                big_report = "\n".join(f"report line {i:03d}" for i in range(1, 221)) + "\n"
                protocol.write_final_report(repo, big_report)
                ready_rep = client.request(
                    "tools/call",
                    {"name": "team_get_final_report", "arguments": {"repo": str(repo)}},
                )
                self.assertFalse(ready_rep["result"]["isError"])
                ready_text = ready_rep["result"]["content"][0]["text"]
                self.assertIn("report line 001", ready_text)
                self.assertIn("report line 200", ready_text)
                self.assertNotIn("report line 201", ready_text)
                self.assertIn("truncated: showing first 200/220 lines", ready_text)

                # 6. team_get_blueprint (before -> ready=False, after 270 lines -> clamped 250)
                bp_missing = client.request(
                    "tools/call",
                    {"name": "team_get_blueprint", "arguments": {"repo": str(repo)}},
                )
                self.assertFalse(bp_missing["result"]["isError"])
                bp_miss_data = json.loads(bp_missing["result"]["content"][0]["text"])
                self.assertFalse(bp_miss_data["ready"])

                big_bp = "\n".join(f"blueprint line {i:03d}" for i in range(1, 271)) + "\n"
                protocol.write_blueprint(repo, big_bp)
                bp_ready = client.request(
                    "tools/call",
                    {"name": "team_get_blueprint", "arguments": {"repo": str(repo)}},
                )
                self.assertFalse(bp_ready["result"]["isError"])
                bp_data = json.loads(bp_ready["result"]["content"][0]["text"])
                self.assertTrue(bp_data["ready"])
                self.assertEqual(bp_data["total_lines"], 270)
                self.assertIn("blueprint line 250", bp_data["blueprint"])
                self.assertNotIn("blueprint line 251", bp_data["blueprint"])
                self.assertIn("truncated: showing first 250/270 lines", bp_data["blueprint"])
            finally:
                rc, stderr_out = client.close()
            self.assertEqual(rc, 0, f"non-zero exit rc={rc}, stderr={stderr_out}")

    def test_mcp_team_start_background_fallback_and_final_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            mock_script = tmp_path / "mock_bg_agy.py"
            mock_script.write_text(MOCK_BG_AGY, encoding="utf-8")

            env = os.environ.copy()
            env["AGY_BIN"] = str(mock_script)
            env["AGY_TEAM_DISABLE_WT"] = "1"
            env["AGY_TEAM_MUTE_CHIME"] = "1"
            env["AGY_TEAM_DISABLE_WEB_ADVISOR"] = "1"

            client = StdioMcpClient(env=env)
            spawned_pids: list[int] = []
            try:
                client.request("initialize", {"protocolVersion": "2025-03-26"})
                client.notify("notifications/initialized")

                start_resp = client.request(
                    "tools/call",
                    {
                        "name": "team_start",
                        "arguments": {
                            "repo": str(repo),
                            "goal": "Build calc",
                            "mode": "auto",
                            "preset": "economy",
                            "phase_mode": "single",
                        },
                    },
                )
                self.assertFalse(start_resp["result"]["isError"], start_resp["result"]["content"][0]["text"])
                start_data = json.loads(start_resp["result"]["content"][0]["text"])
                self.assertTrue(start_data["ok"])
                self.assertEqual(start_data["mode"], "background")
                self.assertEqual(start_data["preset"], "economy")
                self.assertEqual(start_data["phase_mode"], "single")
                self.assertFalse(start_data["resume_run"])
                self.assertIn("fallback_reason", start_data)
                for key in ("commander", "code", "review"):
                    self.assertIsInstance(start_data["pids"][key], int)
                    spawned_pids.append(start_data["pids"][key])
                self.assertEqual(protocol.goal_path(repo).read_text(encoding="utf-8"), "Build calc")
                self.assertTrue(protocol.logs_dir(repo).is_dir())

                deadline = time.monotonic() + 20.0
                final_text = ""
                while time.monotonic() < deadline:
                    rep = client.request(
                        "tools/call",
                        {"name": "team_get_final_report", "arguments": {"repo": str(repo)}},
                    )
                    txt = rep["result"]["content"][0]["text"]
                    if txt.startswith("# FINAL REPORT"):
                        final_text = txt
                        break
                    time.sleep(0.2)

                self.assertTrue(final_text.startswith("# FINAL REPORT"), f"Timed out waiting for report; last={txt}")
                self.assertIn("DONE", final_text)
                self.assertIn("Build calc", final_text)
                self.assertEqual(protocol.load_state(repo).get("preset"), "economy")
            finally:
                for pid in spawned_pids:
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGTERM)
                rc, stderr_out = client.close()
            self.assertEqual(rc, 0, f"non-zero exit rc={rc}, stderr={stderr_out}")

    def test_mcp_invalid_paths_and_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            empty_dir = Path(tmp) / "empty-dir"
            empty_dir.mkdir()

            client = StdioMcpClient()
            try:
                client.request("initialize", {"protocolVersion": "2024-11-05"})

                for tool_name, extra in (
                    ("team_status", {}),
                    ("team_read_board", {}),
                    ("team_send_human_note", {"message": "hello"}),
                    ("team_launch_command", {"goal": "test"}),
                    ("team_start", {"goal": "test", "mode": "background"}),
                    ("team_get_final_report", {}),
                ):
                    resp = client.request(
                        "tools/call",
                        {"name": tool_name, "arguments": {"repo": str(missing), **extra}},
                    )
                    self.assertTrue(resp["result"]["isError"], f"{tool_name} should fail for missing repo")
                    self.assertIn("does not exist", resp["result"]["content"][0]["text"])

                for tool_name, extra in (
                    ("team_status", {}),
                    ("team_read_board", {}),
                    ("team_send_human_note", {"message": "hello"}),
                    ("team_get_final_report", {}),
                ):
                    resp = client.request(
                        "tools/call",
                        {"name": tool_name, "arguments": {"repo": str(empty_dir), **extra}},
                    )
                    self.assertTrue(resp["result"]["isError"], f"{tool_name} should fail for empty dir")

                bad_mode_resp = client.request(
                    "tools/call",
                    {"name": "team_start", "arguments": {"repo": str(empty_dir), "goal": "ship", "mode": "invalid"}},
                )
                self.assertTrue(bad_mode_resp["result"]["isError"])

                bad_preset_start = client.request(
                    "tools/call",
                    {"name": "team_start", "arguments": {"repo": str(empty_dir), "goal": "ship", "preset": "turbo"}},
                )
                self.assertTrue(bad_preset_start["result"]["isError"])

                bad_preset_cmd = client.request(
                    "tools/call",
                    {"name": "team_launch_command", "arguments": {"repo": str(empty_dir), "goal": "ship", "preset": "turbo"}},
                )
                self.assertTrue(bad_preset_cmd["result"]["isError"])

                bad_pm_start = client.request(
                    "tools/call",
                    {"name": "team_start", "arguments": {"repo": str(empty_dir), "goal": "ship", "phase_mode": "invalid"}},
                )
                self.assertTrue(bad_pm_start["result"]["isError"])

                bad_bp_dir = client.request(
                    "tools/call",
                    {"name": "team_get_blueprint", "arguments": {"repo": str(empty_dir)}},
                )
                self.assertTrue(bad_bp_dir["result"]["isError"])

                empty_goal_resp = client.request(
                    "tools/call",
                    {"name": "team_start", "arguments": {"repo": str(empty_dir), "goal": "   ", "mode": "background"}},
                )
                self.assertTrue(empty_goal_resp["result"]["isError"])

                empty_msg_resp = client.request(
                    "tools/call",
                    {"name": "team_send_human_note", "arguments": {"repo": str(empty_dir), "message": "   "}},
                )
                self.assertTrue(empty_msg_resp["result"]["isError"])

                bad_effort_resp = client.request(
                    "tools/call",
                    {
                        "name": "team_launch_command",
                        "arguments": {"repo": str(empty_dir), "goal": "ship", "effort": "ultra"},
                    },
                )
                self.assertTrue(bad_effort_resp["result"]["isError"])
                self.assertIn("effort", bad_effort_resp["result"]["content"][0]["text"].lower())

                unknown_tool = client.request("tools/call", {"name": "no_such_tool", "arguments": {}})
                self.assertEqual(unknown_tool["error"]["code"], -32602)

                unknown_method = client.request("resources/list")
                self.assertEqual(unknown_method["error"]["code"], -32601)

                parse_err = client.send_raw("{not valid json")
                self.assertEqual(parse_err["error"]["code"], -32700)

                ping_resp = client.request("ping")
                self.assertEqual(ping_resp["result"], {})
            finally:
                rc, stderr_out = client.close()
            self.assertEqual(rc, 0, f"non-zero exit rc={rc}, stderr={stderr_out}")


if __name__ == "__main__":
    unittest.main()
