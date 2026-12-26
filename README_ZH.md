# agy-team（中文文档）

[English](./README.md) | [MIT License](./LICENSE)

零三方运行时依赖的本地多代理编码编排器与 stdio MCP 服务器（纯 Python 3.12 标准库）。支持蓝图一次把关、单写者独立工作分支隔离、动态三档模型路由、卫生门禁与断点续跑。

> **免责声明**：本项目为独立开源编排工具，与 Google、Antigravity 或任何模型厂商**无任何隶属、授权或背书关系**。本工具会调度本地 CLI 代理读写文件并操作本地 Git 分支，**使用者须自行审阅蓝图、代码改动及最终 Diff**；作者不对任何误操作、数据损失或第三方 API/额度消耗承担责任。软件按 [MIT 协议](./LICENSE)以“现状（AS IS）”提供，不作任何明示或默示担保。

## 架构概览

- **Commander（`commander.py`）**：负责需求规划、维护 `BLUEPRINT.md` 人工把关门禁、路由模型档位、协调评审循环并输出 `FINAL_REPORT.md`。
- **Worker-Code（`worker.py --role code`）**：在独立本地工作分支（`create_safe_work_branch`）内拥有**唯一写权**。
- **Worker-Review（`worker.py --role review`）**：严格只读审查，执行验证命令与改动文件卫生门禁 `hygiene_gate`（`ruff` `F,SIM` + 可选 `vulture`）。
- **MCP Server（`mcp_server.py`）**：零依赖 JSON-RPC 2.0 stdio 服务，暴露 7 个编排工具。
- **可选网页顾问（`web_advisor.py`）**：可在 4 个受控节点（`plan`、`[ASK_WEB]`、`pre_escalation`、`pre_review`）求助本地 `gemini-web-bridge`；不可用时自动无感降级为纯 CLI（`continue_cli_only`）。

## 核心特性

- **单写者锁**：仅 `Worker-Code` 在独立本地分支写入，评审端只读，避免并发改坏工作区。
- **蓝图一次把关（`phase_mode="blueprint"`）**：先产出 `BLUEPRINT.md` 停在 `BLUEPRINT_REVIEW` 等人工批准一次，放行后自动跑完 `P1..Pn`；也支持 `single` 与 `full_auto`。
- **阶段存档与断点续跑**：状态持久化在 `<repo>/.agent_team/`，支持 `--resume-run` 或 `team_start(resume_run=true)` 续跑。
- **三档模型路由**：支持 `auto`、`economy`、`balanced`、`heavy`、`eco`（注：`start_team.ps1` 的 `ValidateSet` 当前列出了 `auto`/`economy`/`balanced`/`heavy`，如需 `eco` 可走 MCP `team_start`/`team_launch_command` 或 `config.json`）。
- **零运行时依赖**：完全基于 Python 3.12 标准库实现。

## MCP 工具清单（7 个）

| 工具名 | 用途 |
| --- | --- |
| `team_status` | 查询精简运行状态、进度、各角色状态与 `NEED_HUMAN` 标记 |
| `team_read_board` | 读取 `.agent_team/board.md` 末尾内容（上限 120 行） |
| `team_send_human_note` | 原子写入 `APPROVE`、`REVISE`、`SKIP`、`RESUME`、`ABORT` 指令 |
| `team_launch_command` | 生成转义安全的 `start_team.ps1` PowerShell 命令（不直接执行） |
| `team_start` | 异步启动团队（`mode`: `auto` / `wt` / `background`） |
| `team_get_final_report` | 读取 `FINAL_REPORT.md`（上限 200 行）或当前进度摘要 |
| `team_get_blueprint` | 读取 `BLUEPRINT.md`（上限 250 行）与阶段元数据 |

## 快速开始

1. **环境要求**：Windows 10/11（PowerShell 5.1+ / 可选 Windows Terminal `wt.exe`）、Python 3.12+、Git 与已登录的 `agy` CLI。
2. **配置**：编辑 [`config.json`](./config.json)（模板见 [`config.example.json`](./config.example.json)）。如不使用网页顾问，将 `web_advisor.enabled` 设为 `false` 或设置环境变量 `AGY_TEAM_DISABLE_WEB_ADVISOR=1`。
3. **注册 MCP**：将 [`mcp_config.example.json`](./mcp_config.example.json) 合并至你的 MCP 客户端配置（替换 `<PYTHON312_EXE>` 与 `<AGY_TEAM_ROOT>`）。
4. **干跑验证启动命令**：
   ```powershell
   .\start_team.ps1 -Repo "<YOUR_REPO_PATH>" -Goal "只读体检" -Preset auto -PhaseMode single -DryRun
   ```
5. **运行离线测试**（测试环境需安装 `pytest` 与 `ruff`）：
   ```powershell
   python -m pytest test_smoke.py test_mcp.py test_token_and_advisor.py -q
   python -m ruff check --select F,SIM .
   ```

配套调度技能参考：[`skills/agy-team/SKILL.md`](./skills/agy-team/SKILL.md)。

## 许可与免责

基于 [MIT License](./LICENSE) 开源，按“现状（AS IS）”提供。请勿在未经审核的情况下让自动代理执行不可逆删除、生产部署或远程强推操作。
