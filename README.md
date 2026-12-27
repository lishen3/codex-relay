# codex-relay

[English](README.en.md) | 简体中文

**Codex 桌面端实时可见接力编排器**：直接接管本机 Codex 桌面端窗口，分步骤发送提示词、实时在屏幕上看到 Codex 思考与执行、通过底层 `~/.codex/sessions/*.jsonl` 事件流精准判停，并自动执行本地测试验收与失败返工，直到整个长耗时项目完成。

## 为什么做 `codex-relay`？

在使用 Codex 桌面端推进长时间、多阶段的工程项目时，通常会遇到三个痛点：
1. **单轮完成后停机等人**：Codex 做完一个阶段后会停下来等待下一条指令，无法无人值守过夜跑完整个计划；
2. **纯后台 MCP 看不到实时界面且易抢锁**：后台进程执行时桌面端无法实时流式跟屏，且容易触发“已在另一个应用中打开”写锁冲突；
3. **纯模拟按键脚本脆弱易抢发**：靠 `sleep` 猜完成时机极易在 Codex 还在思考或编译时误发下一条，把对话彻底打乱。

`codex-relay` 用**双信号架构**彻底解决这三个问题：

```mermaid
flowchart LR
    Plan["YAML/JSON 多步骤计划<br/>或总控 AI (MCP)"] --> Runner["RelayRunner 主控状态机"]
    Runner -->|"1. 实时可见输入<br/>(cua-driver 无障碍树+剪贴板)"| Desktop["Codex Desktop 桌面端窗口<br/>人眼实时可见流式执行"]
    Desktop -->|"2. 写入原生会话事件"| Rollout["~/.codex/sessions/**/rollout-*.jsonl"]
    Rollout -->|"3. 只读监听 task_started / task_complete"| Watcher["RolloutWatcher 精准判停"]
    Watcher -->|"4. 返回完整回复与耗时"| Runner
    Runner -->|"5. 运行本地验收命令"| Verify["Verifier (pytest / build / lint)"]
    Verify -->|"失败: 自动带报错回传返工"| Runner
    Verify -->|"通过: 写 Checkpoint 并递出下一棒"| Runner
```

## 核心特性

- **实时可见接管，零刷新、零写锁冲突**：通过 [`cua-driver`](https://cua.ai/docs/cua-driver) 识别 Codex 桌面端窗口与无障碍树输入框，采用剪贴板无损粘贴（完美支持中文与多行长提示词，自动备份/恢复原剪贴板），全程在 Codex 桌面端实时可见。
- **底层事件流精准判停（Dual-Signal Detection）**：发送前拍摄 `RolloutBaseline` 快照，发送后监听 `event_msg:task_started` 确认收到、监听 `event_msg:task_complete` / `turn_aborted` 精准判停，并辅以界面“停止生成”按钮状态双校验，绝不误发抢发。
- **自动验收 + 失败返工闭环**：每一步可配置本地 `verify_cmd`（如 `pytest`、`colcon build`、`git diff --check`）；验收失败时自动截取报错回传给 Codex 修复（支持 `max_retries` 次数上限与连续失败熔断）。
- **原子 Checkpoint 断点续跑 + 运行报告**：每一步自动原子落盘 `.checkpoint.json`，中断后 `--resume` 无缝跳过已完成步骤；运行结束自动生成 `.report.md` 汇总报告。
- **安全护栏**：发送前自动检测 Codex 是否仍在生成（停止按钮）或被外部应用锁定（重试提示），避免打断正在运行的任务。
- **双形态接入（CLI + 零依赖 stdio MCP Server）**：既可独立命令行挂机运行，也可直接作为 MCP Server 接入 Antigravity、Claude Code 等总控 Agent，让总控在对话里直接驱动你的 Codex 桌面端。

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

### 5. 运行多阶段 YAML 接力计划（带本地验收与自动返工）

参考 [examples/sample_plan.yaml](examples/sample_plan.yaml) 编写你的分步计划，然后执行：

```bash
codex-relay run examples/sample_plan.yaml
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

暴露工具：
- `relay_doctor`：检查桌面驱动与 Codex 窗口状态
- `relay_list_sessions`：列出本地 Codex 会话
- `relay_send_and_wait`：实时向桌面端发送一条提示词并等待 `task_complete`
- `relay_run_plan`：按 YAML/JSON 计划执行多阶段接力与验收
- `relay_status`：查询 Checkpoint 运行状态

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
