# codex-relay

[English](README.en.md) | 简体中文 · **[Linux 版指南](docs/LINUX.md)** | **[Windows 版指南](docs/WINDOWS.md)**

**Codex Relay — 让 Codex 接着干活，你先去睡觉。**

睡前把多阶段任务安排好，`codex-relay` 会直接驱动你屏幕上的 Codex 桌面端按顺序执行、自动跑测试检查结果、出错自动返工；**半夜撞额度上限自动保存进度、按官方重置时间戳休眠并在恢复后自动续跑**；遇到人工审批弹窗或异常立即暂停并推送飞书/微信通知，醒来直接查看晨间验收报告。

> 底层定位：面向 Codex 桌面端的**实时可见接力与自主迭代编排器**——支持无障碍树实时可见输入、底层 `~/.codex/sessions/*.jsonl` 强轮次绑定判停、断点指纹续跑，以及总控 AI（如 Antigravity）驱动的客观取证、独立裁判终验收与多轮再规划闭环。

## 为什么做 `codex-relay`？

在使用 Codex 桌面端推进长时间、多阶段的工程项目时，通常会遇到三个痛点：
1. **单轮完成后停机等人**：Codex 做完一个阶段后会停下来等待下一条指令，无法无人值守过夜跑完整个计划；
2. **纯后台 MCP 看不到实时界面且易抢锁**：后台进程执行时桌面端无法实时流式跟屏，且容易触发“已在另一个应用中打开”写锁冲突；
3. **纯模拟按键脚本脆弱易抢发**：靠 `sleep` 猜完成时机极易在 Codex 还在思考或编译时误发下一条，把对话彻底打乱。

`codex-relay` 用**双信号架构**彻底解决这三个问题：

```mermaid
flowchart LR
    Plan["多步骤方案<br/>(总控 AI / YAML)"] --> Runner["RelayRunner 主控状态机"]
    Runner -->|"1. 实时可见输入<br/>(cua-driver 无障碍树+剪贴板)"| Desktop["Codex Desktop 桌面端窗口<br/>人眼实时可见流式执行"]
    Desktop -->|"2. 写入原生会话事件"| Rollout["~/.codex/sessions/**/rollout-*.jsonl"]
    Rollout -->|"3. 只读监听 task_started / task_complete"| Watcher["RolloutWatcher 精准判停"]
    Watcher -->|"4. 返回完整回复与耗时"| Runner
    Runner -->|"5. 单步本地验收"| Verify["Verifier (pytest / build / lint)"]
    Verify -->|"失败: 带报错回传返工"| Runner
    Verify -->|"整轮完成"| Audit["AuditBundle 客观取证<br/>(git diff + 检查矩阵 + Checkpoint)"]
    Audit -->|"6. 审查完成度与打分 (0-100)"| Review["总控 AI 自主审查 / review_cmd"]
    Review -->|"未达标 & 未触达护栏:<br/>基于缺口重新制定下一轮方案"| Plan
    Review -->|"达标 / 触达护栏"| Done["输出多轮演进总报告"]
```

## 核心特性

- **实时可见接管，零刷新、零写锁冲突**：通过 [`cua-driver`](https://cua.ai/docs/cua-driver) 识别 Codex 桌面端窗口与无障碍树输入框（支持长对话自动扩超时重试），采用剪贴板无损粘贴，全程在 Codex 桌面端实时可见。
- **v0.5.1 无人多轮自主迭代（Autopilot 长跑闭环）**：
  - **一次确认《总目标契约》，整晚免确认多轮自动迭代**：通过 `autonomous_mode=true`、`desired_outcome`（最终期望效果）、`milestones`（阶段里程碑）、`min_rounds`（防第 1 轮草率提前收工）与 `stop_at` / `max_runtime_hours`（到点自动收尾），让总控 AI（Antigravity）每轮结束后自动找新问题、**免确认自动制定下一轮方案**、继续派给 Codex 执行，并每轮自动向微信/飞书推送进度战报！
- **v0.5.0 无人值守三大核心能力（额度自动续跑 + 夜间托管 + 手机通知）**：
  - **额度恢复后自动续跑**：直接解析 Codex 原生 `token_count.rate_limits.resets_at` 精确重置时间戳（辅以 UI/文本时间解析与退避兜底），撞限额自动进入 `waiting_quota` 休眠、零对话污染，恢复后无缝续跑（支持 `codex-relay quota` 与 MCP `relay_quota` 一键查余量）；
  - **真正的夜间托管模式（`night_mode`）**：支持 `stop_at` 跨午夜截止时间、`max_runtime_hours`、`max_quota_wait_hours`；检测到当前在 `main`/`master` 时**自动新建并切到 `codex-relay/night-*` 安全托管分支**；实时监测桌面端审批弹窗（`Approve`/`允许`），遇高危授权立即暂停；结束自动生成 `morning_report.md` 晨间验收报告（示例见 [examples/night_mode_plan.yaml](examples/night_mode_plan.yaml)）；
  - **零依赖手机通知推送**：内置 **飞书机器人卡片（支持签名）**、**企业微信机器人 Markdown**、**个人微信（Server酱）**、Telegram、钉钉与通用 Webhook，额度等待、审批暂停、失败早停、晨间完工直推手机（支持 `codex-relay notify-test` 一键测通）。
- **底层事件流精准判停与强轮次绑定（v0.4.1 加固）**：发送前对已知会话建立全量基线快照，发送后必须确认本轮新 `task_started` 并只接受对应 `turn_id` 的完成/中止事件；多会话并行时结合工作目录与提示词指纹隔离，归属不明时自动返回 `ambiguous` 暂停接力，杜绝旧任务结束或串台误判。
- **单步验收 + 自动返工 + 无效循环早停**：每一步可配置本地 `verify_cmd`，失败自动截取报错回传给 Codex 修复；连续出现相同报错且工作区无实质代码变更时提前早停，避免白烧额度。
- **三权分立终验收与硬闸门（v0.4.0 / v0.4.1）**：
  - `AcceptanceCriterion` 用户视角验收清单（支持 UI 排版/文字溢出/换行/帧率流畅度/功能/稳定性分类与 `must_pass` 必过项全覆盖校验，漏评或未过一律拒绝放行）；
  - `AuditBundle` 视觉/性能附件挂载与完整性核验（自动校验本地 `checkpoint` 执行状态及 `evidence_artifacts` 存在性，执行失败或证据缺失即使高分也拦截）；
  - `relay_prepare_judge_brief` 零偏见裁判包生成器：自动剥离开发过程与自夸汇报，只把固定用户视角标准、客观证据和上轮未过项（防审美震荡）交给**全新无上下文独立裁判 Subagent**，先盲查挑刺再逐条判 Pass/Fail，结论落地后**立即销毁该裁判**，下轮重开全新裁判；
  - `IterationSession` 强护栏覆盖 MCP 与 CLI 全链路（必选检查全绿、本地任务执行成功、必过项全覆盖且全过、证据完整、0 个 `critical` 盲查缺陷、分数达标、最大轮数与停滞早停、一次性裁判 `judge_session_id` 防复用）。
  - 随仓附带 Antigravity 专属闭环技能 [skills/codex-relay-autoloop/SKILL.md](skills/codex-relay-autoloop/SKILL.md)，装入 `~/.gemini/config/skills/` 后任意新对话自动按三权分立闭环运转。
- **步骤指纹原子 Checkpoint 断点续跑 + 双形态接入（CLI + 零依赖 stdio MCP Server）**：每步记录内容、验收命令、工作目录与上游链式指纹，修改任务定义后 `--resume` 自动失效重跑，避免假完成。

## 平台支持（Linux 版 / Windows 版独立分层）

`codex-relay v0.3.0` 将与操作系统耦合的桌面驱动、安装脚本与配置模板彻底分离，默认按宿主系统自动路由，也支持 `--platform linux|windows` 显式指定：

| 平台版本 | 专属驱动 | 安装与使用文档 | MCP 配置模板 | 示例计划 |
|---|---|---|---|---|
| **Linux 版**（X11 / AT-SPI2） | `linux-cua`（[linux_cua.py](src/codex_relay/drivers/linux_cua.py)） | [docs/LINUX.md](docs/LINUX.md) | [examples/mcp_config.linux.json](examples/mcp_config.linux.json) | [examples/sample_plan.yaml](examples/sample_plan.yaml) |
| **Windows 版**（Windows 10/11 UIA） | `windows-cua`（[windows_cua.py](src/codex_relay/drivers/windows_cua.py)） | [docs/WINDOWS.md](docs/WINDOWS.md) + [scripts/windows/install.ps1](scripts/windows/install.ps1) | [examples/mcp_config.windows.json](examples/mcp_config.windows.json) | [examples/sample_plan.windows.yaml](examples/sample_plan.windows.yaml) |

## 环境要求

- Python 3.10+
- 已安装并登录的 Codex / ChatGPT 桌面端
- [`cua-driver`](https://cua.ai/docs/cua-driver)（用于跨平台 Linux X11 / macOS / Windows 桌面控制）

## 快速开始

### 1. 安装

```bash
git clone https://github.com/lishen3/codex-relay.git
cd codex-relay
pip install -e ".[dev]"
```

### 2. 环境体检（确认桌面驱动与 Codex 窗口就绪）

```bash
codex-relay doctor
```

### 3. 查看本机 Codex 会话

```bash
codex-relay sessions --limit 10
```

### 4. 单轮实时发送并等待完成

打开 Codex 桌面端并切换到目标项目的会话窗口，运行：

```bash
codex-relay send "请检查 tests/ 目录下的测试并汇报当前测试通过情况，不要修改代码。"
```

### 5. 运行多阶段 YAML 接力计划（支持夜间托管 + 额度自动续跑 + 飞书/微信推送）

参考 [examples/sample_plan.yaml](examples/sample_plan.yaml) 或夜间托管模板 [examples/night_mode_plan.yaml](examples/night_mode_plan.yaml) 编写分步计划，然后执行：

```bash
# 普通运行
codex-relay run examples/sample_plan.yaml

# 夜间托管模式（自动切托管分支、到 08:00 收尾、撞额度自动等待续跑、推送飞书/微信）
codex-relay run examples/night_mode_plan.yaml --night-mode --stop-at 08:00 --max-hours 8

# 查看当前本机 Codex 额度占用与精确重置时间
codex-relay quota

# 测试飞书 / 企业微信 / 个人微信通知是否通畅（推荐通过环境变量设置密钥）
codex-relay notify-test
```

若中途中断，可使用生成的 Checkpoint 断点续跑：

```bash
codex-relay run examples/sample_plan.yaml --resume .codex-relay/relay_YYYYMMDDTHHMMSSZ.checkpoint.json
```

### 6. 作为 MCP Server 接入 Antigravity / Claude Code

在你的 MCP 配置文件中加入：

```json
{
  "mcpServers": {
    "codex-relay": {
      "command": "codex-relay",
      "args": ["mcp"]
    }
  }
}
```

暴露工具（共 11 个）：
- **基础实时接力与无人值守**：
  - `relay_doctor`：检查桌面驱动（`linux-cua` / `windows-cua`）与 Codex 窗口状态
  - `relay_list_sessions`：列出本地 Codex 会话
  - `relay_quota`：读取本机 Codex 最新额度占用率与精确重置时间戳
  - `relay_send_and_wait`：实时向桌面端发送一条提示词并等待 `task_complete`
  - `relay_run_plan`：按 YAML/JSON 计划执行多阶段接力、夜间托管、额度自动续跑与手机通知
  - `relay_status`：查询 Checkpoint 运行状态
- **v0.4.0 三权分立终验收与多轮再规划闭环**：
  - `relay_iteration_init`：初始化多轮迭代会话（设定结构化用户视角验收清单、`require_fresh_judge`、`target_score`、`max_rounds` 与停滞护栏）
  - `relay_audit_run`：采集客观证据包（git diff + 检查矩阵 + Checkpoint + UI 截图/性能附件）
  - `relay_prepare_judge_brief`：生成剥离开发偏见的全新一次性裁判任务包（先盲查问题 → 再逐条判 Pass/Fail → 核验上轮未过项防震荡）
  - `relay_record_review`：记录独立裁判的盲查缺陷、逐条裁决与分值，执行 6 重强护栏并返回是否继续再规划下一轮
  - `relay_iteration_status`：查询多轮演进曲线与每轮独立裁判记录

### 直接复制就能用的 4 种调用话术

在接入 `codex-relay` MCP 后，先打开你的 **Codex 桌面端**并切换到目标项目会话窗口（不要最小化），然后在 Antigravity / Claude Code 等总控 AI 的任意新对话里直接复制以下话术即可：

#### 1. 通宵无人多轮自主迭代（定好大方向和最终效果，确认一次就去睡觉，最推荐！）

```text
/goal 请使用 codex-relay 的通宵无人多轮自主迭代模式（v0.5.1 Autopilot）推进 <项目路径>：
- 大方向：<你想做什么，例如“把商城订单与支付模块做到生产可用”>
- 最终期望效果：<你早上醒来想看到的最终效果，例如“全流程零报错、UI 无溢出错位、核心单测全绿、边界异常全覆盖”>
- 夜间边界：最多跑 10 轮，最少打磨 3 轮，目标分值 90 分，最晚明早 08:00 自动收尾。

请按以下协议执行：
1. 先检查现状，给我一份《总目标契约》（拆解 3~5 个阶段里程碑、明确用户视角必过验收项、第 1 轮计划）；
2. 等我回复确认这一次后，调用 relay_iteration_init（开启 autonomous_mode=true、require_fresh_judge=true、notify_each_round=true、min_rounds=3、max_rounds=10、stop_at="08:00"），我就会离开电脑去睡觉；
3. 从第 1 轮结束起，**后续第 2~N 轮自动改进方案无需再等我确认**：每轮完成后自动 relay_audit_run 客观取证 -> 召唤全新一次性独立裁判按最终期望效果和剩余里程碑深挖新问题 -> 立即销毁裁判 -> 调用 relay_record_review（自动推微信/飞书本轮战报）-> 只要还有未完成里程碑或未达标，立即免确认自动制定下一轮方案并驱动 Codex 桌面端（开启 night_mode 自动切托管分支与额度自动续跑）继续执行；
4. 仅在全部里程碑与必过项达标、到达 08:00 截止时间、触发停滞护栏或遇到高危审批红线时停止，并在最后输出完整晨间演进报告。
```

#### 2. 单轮/短程三权分立终验收闭环（白天可控多轮打磨）

```text
请帮我推进 <项目路径> 的 <核心目标>，最终要达到高质量可交付效果。
请严格使用 codex-relay 的三权分立闭环（运动员 Codex + 教练反重力 + 一次性独立裁判）：
1. 先盲查现状问题，并制定明确的用户视角验收标准（含功能、UI 排版/文字溢出/换行、操作流畅度/性能等必过项），调用 relay_iteration_init 开启 require_fresh_judge=true、目标分值 88 分和最多 4 轮上限；
2. 制定第 1 轮方案（等我确认后），通过 relay_run_plan / relay_send_and_wait 实时驱动我屏幕上的 Codex 桌面端执行；
3. 每轮结束后，调用 relay_audit_run 抓取真实 git diff、测试结果与必要的 UI 截图/性能附件，再用 relay_prepare_judge_brief 生成零偏见裁判包；
4. 召唤一个全新、无开发上下文的只读独立裁判 Subagent 先盲查挑刺再逐条判 Pass/Fail；拿到结论后立即销毁该裁判，并调用 relay_record_review 落盘；
5. 若存在未通过的必过项或未达标（且未触发护栏），由你针对裁判缺陷自主制定下一轮改进方案推给 Codex 修改，下轮验收重新召唤全新裁判，循环直到终验收通过并输出多轮演进报告。
```

> 提示：将仓库中的 `skills/codex-relay-autoloop/SKILL.md` 复制到 `~/.gemini/config/skills/codex-relay-autoloop/SKILL.md` 后，Antigravity 会自动内置上述闭环规范。过夜无人值守时可在开头加上 `/goal`。

#### 2. 先定方案，再实时一棒接一棒推进

```text
先帮我检查 <项目路径> 的现状并制定一份分阶段执行方案。
等我确认方案后，你用 codex-relay MCP（relay_send_and_wait）一棒接一棒把每一步提示词实时发到我屏幕上的 Codex 桌面端执行；
每轮等它完成后你帮我验收并跑测试，不通过就继续发报错让它修复，通过就发下一棒，直到全部完成。
```

#### 3. 单次发一条指令给 Codex 桌面端并等待结果

```text
用 codex-relay 的 relay_send_and_wait 把下面这条提示词实时发到我现在的 Codex 桌面端窗口，等它执行完后把结果汇总给我：
“请检查 tests/ 目录并运行单测，不要修改代码。”
```

#### 4. 按 YAML 计划一键全自动跑完（带本地验收与断点续跑）

```text
先帮我把这份多步骤计划写成 plan.yaml（每步带上 verify_cmd 本地测试命令），确认后直接调用 codex-relay 的 relay_run_plan 实时驱动我的 Codex 桌面端跑完。
```

若中途中断，直接发送：

```text
用 codex-relay 从刚才生成的 .checkpoint.json 断点续跑剩下的步骤。
```

## 运行测试

```bash
pytest -v -p no:cacheprovider tests/
```

## 安全使用说明

- 桌面只有一个输入焦点：在 `codex-relay` 往 Codex 输入框粘贴发送的那 1~2 秒内请勿抢夺鼠键；Codex 自身思考与执行期间可自由看屏。
- 过夜无人值守时，请关闭系统自动休眠与锁屏，并确保计划中的每一步都设置了合理的 `verify_cmd`、`max_retries` 和 `timeout_sec`。
- `codex-relay` 仅只读解析 `~/.codex/sessions/*.jsonl` 与 `~/.codex/state_5.sqlite`，不修改 Codex 内部数据库。

## License

[MIT](LICENSE)
