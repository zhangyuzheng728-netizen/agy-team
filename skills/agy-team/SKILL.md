---
name: agy-team
description: >-
  Orchestrate local multi-step development or refactoring tasks via the agy-team
  MCP server. Use when dispatching a task charter to agy-team, polling team
  progress, reviewing blueprints, handling NEED_HUMAN approvals, sending
  incremental notes, or fetching the final report.
---

# agy-team 调度规范

使用 `agy-team` MCP 协调本地多代理开发时，严格遵守以下规则：

## 1. 发车与模式选择
- 大/多模块任务优先用 `team_start(..., preset="auto", phase_mode="blueprint")` 发车：先出 `BLUEPRINT.md` 把关一次，批准后 `P1..Pn` 全自动连跑。
- 小型单阶段任务可设 `phase_mode="single"`；中断续跑传 `resume_run=true`；需手动分屏时调用 `team_launch_command`。
- 默认使用 `preset="auto"` 让团队按子任务难度自动选档并在 `REVISE` 返工时自动升档；仅在用户明确要求省额度或指定模型时覆写。

## 2. 写权唯一红线
- 团队处于 `RUNNING` 或 `NEED_HUMAN` 期间，桌面端对目标仓库保持**严格只读**，**严禁直接编辑、写入或删除仓库源码**。
- 任何补充需求、纠偏或状态控制指令，一律通过 `team_send_human_note` 投递给团队。

## 3. 蓝图把关与 `NEED_HUMAN` 门禁
- 巡检进度仅调用 `team_status` 与 `team_read_board(tail_lines=40)`。
- 若 `gate="BLUEPRINT_REVIEW"`，先调用 `team_get_blueprint` 将蓝图（架构、标杆依据、阶段契约）呈给用户把关，**严禁擅自批准**。
- 获用户授权后，调用 `team_send_human_note`，首行顶格写：`APPROVE`（可附第二行起微调意见） / `REVISE`（附修改意见） / `SKIP` / `RESUME` / `ABORT`。

## 4. 后台哨兵自动回传
- 桌面端调用 `team_start` 发车，或调用 `team_send_human_note` 发送 `APPROVE`/`REVISE`/`RESUME` 后，立即在**后台终端**启动只读哨兵：`python <TEAM_ROOT>\wait_event.py --repo <repo> --wait-change`。
- 收到后台哨兵完成通知后，自动读取其输出的 CLI 摘要（必要时补调 `team_get_blueprint` 或 `team_get_final_report`），直接向用户汇报结果或请示拍板，无需用户手动来问。
- 哨兵只读轮询且不改写目标仓库；等待期间严禁直接编辑仓库或终止正在运行的团队进程。

## 5. 终验交付
- 确认团队完成后，调用 `team_get_final_report` 获取并向用户返回精简最终结果。
- 不向用户刷屏输出中间轮次的冗长过程或完整日志。
