# codex-relay Linux 使用指南

本文档面向 **Linux（X11 桌面，如 Ubuntu 22.04 / 24.04）** 用户；Windows 用户请参阅 [docs/WINDOWS.md](WINDOWS.md)。

## 1. 环境准备

- Linux X11 桌面会话（已启用 AT-SPI2 无障碍服务）
- Python 3.10+
- 已安装并登录的 Linux 版 Codex / ChatGPT 桌面端
- Linux 版 `cua-driver`（通常位于 `~/.local/bin/cua-driver` 或 `PATH` 中）

## 2. 安装与接入

```bash
git clone https://github.com/lishen3/codex-relay.git
cd codex-relay
pip install --user -e ".[dev]"

# 安装 Antigravity 自主审查闭环全局技能
mkdir -p ~/.gemini/config/skills/codex-relay-autoloop
cp skills/codex-relay-autoloop/SKILL.md ~/.gemini/config/skills/codex-relay-autoloop/SKILL.md
```

体检（确认驱动为 `linux-cua` 且窗口就绪）：

```bash
codex-relay --platform linux doctor
```

将 [examples/mcp_config.linux.json](../examples/mcp_config.linux.json) 合并进 `~/.gemini/config/mcp_config.json` 即可在 Antigravity / Claude Code 中使用全部 9 个 MCP 工具。

## 3. Linux 过夜无人值守建议

1. 在系统「设置 → 电源 / 隐私」中关闭自动挂起与自动锁屏（可按显示器物理按键关屏）；
2. 保持 Codex 桌面端窗口在前台可见、不要最小化；
3. 若单条会话历史极长（节点数 > 800），`linux-cua` 已内置 8s → 20s 双阶段重试；建议每个独立专项在项目文件夹下新开一条干净会话以获得最佳速度。
