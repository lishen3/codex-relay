# codex-relay Windows 使用指南

本文档专门面向 **Windows 10 / Windows 11** 用户，与 Linux 版（[docs/LINUX.md](LINUX.md)）清晰区分。

## 与 Linux 版的核心区别

| 维度 | Windows 版 (`windows-cua`) | Linux 版 (`linux-cua`) |
|---|---|---|
| 桌面无障碍框架 | Windows UI Automation (UIA) | Linux X11 + AT-SPI2 |
| 输入框控件查询 | `edit\|textbox\|document\|entry` | `entry\|text` |
| 窗口进程归一化 | 自动剥离 `.exe`（识别 `ChatGPT.exe` / `Codex.exe`，过滤 `msedge.exe` / `chrome.exe`） | 原生 X11 应用名（`Chatgpt` / `Codex`） |
| 驱动二进制查找 | 自动搜索 `PATH`、`%USERPROFILE%\.local\bin`、`%LOCALAPPDATA%\cua-driver`、`WinGet`、`scoop` 下的 `cua-driver.exe` | `~/.local/bin/cua-driver`、`/usr/local/bin/cua-driver` |
| 会话目录默认路径 | `%USERPROFILE%\.codex\sessions`（可用 `CODEX_HOME` 指向 WSL2） | `~/.codex/sessions` |
| MCP 配置模板 | [examples/mcp_config.windows.json](../examples/mcp_config.windows.json) | [examples/mcp_config.linux.json](../examples/mcp_config.linux.json) |

---

## 1. 环境准备

- Windows 10 / 11（桌面已登录，非锁屏状态）
- Python 3.10+（勾选 *Add Python to PATH*）
- 已安装并登录的 Windows 版 Codex / ChatGPT 桌面端
- Windows 版 `cua-driver.exe`（已加入 `PATH` 或位于 `%LOCALAPPDATA%\cua-driver\`）

## 2. PowerShell 一键安装

打开 PowerShell，执行：

```powershell
git clone https://github.com/lishen3/codex-relay.git
cd codex-relay
powershell -ExecutionPolicy Bypass -File scripts\windows\install.ps1
```

该脚本会自动完成：
1. 安装 `codex-relay` 与测试依赖；
2. 将自主审查闭环技能安装到 `%USERPROFILE%\.gemini\config\skills\codex-relay-autoloop\SKILL.md`；
3. 检查 `cua-driver.exe` 并输出可直接粘贴的 Windows MCP 配置。

## 3. 体检与验证

打开 Windows 版 Codex 桌面端并切换到目标项目会话（保持窗口可见、不要最小化），运行：

```powershell
codex-relay --platform windows doctor
```

确认输出中：
- `"platform": "windows"`
- `"driver": "windows-cua"`
- `"ok": true`
- `"window"` 正确指向你的 `ChatGPT` / `Codex` 窗口。

## 4. 接入 Antigravity / Claude Code MCP

将 [examples/mcp_config.windows.json](../examples/mcp_config.windows.json) 的内容合并到 `%USERPROFILE%\.gemini\config\mcp_config.json`：

```json
{
  "mcpServers": {
    "codex-relay": {
      "command": "codex-relay",
      "args": ["--platform", "windows", "mcp"],
      "env": {
        "CODEX_RELAY_PLATFORM": "windows"
      }
    }
  }
}
```

> 若 `codex-relay` 不在系统 PATH 中，可将 `"command"` 改为 `python`，`"args"` 改为 `["-m", "codex_relay.cli", "--platform", "windows", "mcp"]`。

## 5. WSL2 混合开发场景（关键提示）

如果你的代码仓库在 **WSL2（Ubuntu）** 中，但你用的是 **Windows 桌面端窗口**：
- 先确认你的 Codex 桌面端实际把 `rollout-*.jsonl` 写在哪里：
  - 若写在 Windows 原生目录（默认 `%USERPROFILE%\.codex\sessions`），无需额外配置；
  - 若写在 WSL2 内，可通过 UNC 路径指定 `CODEX_HOME`，例如：
    ```powershell
    $env:CODEX_HOME = "\\wsl$\Ubuntu\home\<username>\.codex"
    codex-relay --platform windows sessions --limit 5
    ```
- `plan.yaml` 中的 `verify_cmd` 建议写成 `python -m pytest -q` 或 `wsl -e bash -lc "cd /path && pytest -q"`。

## 6. Windows 过夜无人值守准备

1. **关闭自动睡眠与锁屏**：在 Windows「设置 → 系统 → 电源和电池」中将睡眠设为“从不”，并在「账户 → 登录选项」关闭闲置自动锁屏（可按显示器物理电源键关屏）。
2. **避免 UAC / 管理员权限不匹配**：如果 Codex 桌面端以普通用户启动，请以**普通用户**运行 `codex-relay`（不要一高一低，否则 Windows UIPI 会阻止跨权限输入）。
3. **关闭输入法全角干扰**：`codex-relay` 通过剪贴板 `Ctrl+V` 粘贴完整中文/多行内容，不受中文输入法打字干扰；只需确保发送的 1~2 秒内不手动抢占键盘焦点。

## 7. 常见排障

- **`cua-driver binary not found`**：用 `--cua-bin "C:\path\to\cua-driver.exe"` 显式指定路径，或把所在目录加入系统 `PATH`。
- **`Could not locate Codex composer input element`**：确认窗口未最小化、未处于登录/设置弹窗页；如使用自定义语言界面，可在 `RelayConfig.input_hints` 补充输入框占位词。
- **匹配到 Edge/Chrome 里的网页版 ChatGPT**：确保原生 `ChatGPT.exe` / `Codex.exe` 已打开，驱动默认会优先排除 `msedge.exe` / `chrome.exe` 等浏览器进程。
