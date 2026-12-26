# agy-team

[中文文档](./README_ZH.md) | [MIT License](./LICENSE)

Zero-dependency local multi-agent coding orchestrator and stdio MCP server (Python 3.12 stdlib only) featuring a one-shot blueprint gate, single-writer branch isolation, dynamic 3-tier model routing, hygiene checks, and resumable phase handoff.

> **Disclaimer**: `agy-team` is an independent open-source orchestration tool. It is **not** affiliated with, endorsed by, or sponsored by Google, Antigravity, or any model provider. Because it invokes local agent CLIs that read/write files and manage local Git branches, **you must review every blueprint and code diff yourself**. The authors assume no liability for accidental edits, data loss, or third-party API/quota consumption. Provided **"AS IS"** without warranty under the [MIT License](./LICENSE).

## Architecture

- **Commander (`commander.py`)**: Plans work, enforces the `BLUEPRINT.md` review gate, routes task tiers, coordinates review loops, and writes `FINAL_REPORT.md`.
- **Worker-Code (`worker.py --role code`)**: Holds the **sole write authority** inside a dedicated local work branch (`create_safe_work_branch`).
- **Worker-Review (`worker.py --role review`)**: Strictly read-only reviewer running verification checks and the changed-files `hygiene_gate` (`ruff` `F,SIM` + optional `vulture`).
- **MCP Server (`mcp_server.py`)**: Zero-dependency JSON-RPC 2.0 stdio server exposing 7 orchestration tools.
- **Optional Web Advisor (`web_advisor.py`)**: Optionally consults a local browser bridge (`gemini-web-bridge`) at 4 bounded checkpoints (`plan`, `[ASK_WEB]`, `pre_escalation`, `pre_review`), degrading gracefully to CLI-only (`fallback_on_unavailable: "continue_cli_only"`).

## Core Features

- **Single-writer lock**: Only `Worker-Code` writes to the repository on an isolated local work branch; `Worker-Review` is read-only.
- **One-shot Blueprint gate (`phase_mode="blueprint"`)**: Generates `BLUEPRINT.md` for a single human approval (`BLUEPRINT_REVIEW`), then runs phases `P1..Pn` automatically. Also supports `single` and `full_auto`.
- **Phase handoff & resumable runs**: Persists state under `<repo>/.agent_team/` so interrupted runs can resume via `--resume-run` or `team_start(resume_run=true)`.
- **3-tier model routing & presets**: Supports `auto`, `economy`, `balanced`, `heavy`, and `eco` (note: `start_team.ps1` `ValidateSet` lists `auto`/`economy`/`balanced`/`heavy`; pass `eco` via MCP `team_start`/`team_launch_command` or `config.json`).
- **Zero runtime pip dependencies**: Built strictly on Python 3.12 standard library.

## MCP Tools (7)

| Tool | Purpose |
| --- | --- |
| `team_status` | Read concise run status, progress, active roles, and `NEED_HUMAN` flag |
| `team_read_board` | Read trailing lines of `.agent_team/board.md` (clamped to max 120 lines) |
| `team_send_human_note` | Atomically write `APPROVE`, `REVISE`, `SKIP`, `RESUME`, or `ABORT` directives |
| `team_launch_command` | Build an escaped PowerShell command for `start_team.ps1` without executing it |
| `team_start` | Launch the team asynchronously (`mode`: `auto` / `wt` / `background`) |
| `team_get_final_report` | Read `FINAL_REPORT.md` (up to 200 lines) or current progress summary |
| `team_get_blueprint` | Read `BLUEPRINT.md` (up to 250 lines) and planned phase metadata |

## Quick Start

1. **Requirements**: Windows 10/11 (PowerShell 5.1+ / optional Windows Terminal `wt.exe`), Python 3.12+, Git, and an authenticated `agy` CLI.
2. **Configure**: Edit [`config.json`](./config.json) (copy from [`config.example.json`](./config.example.json) if needed). To disable optional web advice, set `web_advisor.enabled: false` or `AGY_TEAM_DISABLE_WEB_ADVISOR=1`.
3. **Register MCP**: Merge [`mcp_config.example.json`](./mcp_config.example.json) into your MCP client configuration (replace `<PYTHON312_EXE>` and `<AGY_TEAM_ROOT>`).
4. **Dry-run 3-pane launch**:
   ```powershell
   .\start_team.ps1 -Repo "<YOUR_REPO_PATH>" -Goal "Read-only audit" -Preset auto -PhaseMode single -DryRun
   ```
5. **Run offline tests** (requires `pytest` and `ruff` in your test environment):
   ```powershell
   python -m pytest test_smoke.py test_mcp.py test_token_and_advisor.py -q
   python -m ruff check --select F,SIM .
   ```

Optional companion skill: [`skills/agy-team/SKILL.md`](./skills/agy-team/SKILL.md).

## License & Disclaimer

Released under the [MIT License](./LICENSE). This software is provided **"AS IS"**, without warranty of any kind. Users are solely responsible for reviewing generated plans, code diffs, Git actions, and any third-party model usage or costs.
