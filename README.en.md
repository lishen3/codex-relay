# codex-relay

English | [简体中文](README.md)

**Real-time visible desktop relay orchestrator for Codex Desktop.** Drive your live Codex Desktop window step by step, watch prompts and responses stream in real time, detect turn completion reliably from `~/.codex/sessions/*.jsonl`, and automatically run local verification & rework loops until multi-hour projects finish.

## Why `codex-relay`?

When running long, multi-stage engineering projects in Codex Desktop:
1. **Manual babysitting**: Codex stops after each milestone and waits for the next prompt.
2. **Headless MCP lacks live UI visibility**: Background MCP sessions do not stream live inside the Codex Desktop UI and can hold exclusive writer locks (`open in another app`).
3. **Naive GUI macros misfire**: Guessing completion with fixed `sleep` timers sends prompts mid-thought or mid-build and corrupts the session.

`codex-relay` combines **visible GUI dispatch** with **deterministic rollout-log completion detection**:

```mermaid
flowchart LR
    Plan["YAML/JSON Plan<br/>or Orchestrator AI (MCP)"] --> Runner["RelayRunner State Machine"]
    Runner -->|"1. Visible GUI input<br/>(cua-driver AX + clipboard)"| Desktop["Codex Desktop Window<br/>Live streaming execution"]
    Desktop -->|"2. Appends native turn events"| Rollout["~/.codex/sessions/**/rollout-*.jsonl"]
    Rollout -->|"3. Read-only watch task_started / task_complete"| Watcher["RolloutWatcher"]
    Watcher -->|"4. Structured reply & timing"| Runner
    Runner -->|"5. Run local verify_cmd"| Verify["Local Verifier (pytest / build / lint)"]
    Verify -->|"Fail: auto-send error excerpt for rework"| Runner
    Verify -->|"Pass: atomic checkpoint & next step"| Runner
```

## Key Features

- **Visible real-time dispatch with zero writer-lock conflicts**: Locates the Codex Desktop window and composer input via [`cua-driver`](https://cua.ai/docs/cua-driver) accessibility trees and pastes Unicode/multi-line prompts cleanly (with automatic clipboard save/restore).
- **Dual-signal completion detection**: Snapshots a `RolloutBaseline` before sending, waits for `event_msg:task_started` acknowledgment, then resolves on `event_msg:task_complete` / `turn_aborted` cross-checked against UI busy state.
- **Automated local verification & rework**: Run any `verify_cmd` after each step; on non-zero exit, feed a bounded error excerpt back to Codex up to `max_retries` times with consecutive-failure circuit breaking.
- **Atomic checkpoints & Markdown reports**: Resume interrupted multi-hour runs via `--resume` without repeating passed steps.
- **CLI + Zero-dependency stdio MCP Server**: Use standalone from the terminal or plug directly into Antigravity, Claude Code, or any MCP-compatible orchestrator.

## Quick Start

```bash
pip install -e ".[dev]"
codex-relay doctor
codex-relay sessions --limit 10
codex-relay send "Inspect tests/ and report current test status without modifying files."
codex-relay run examples/sample_plan.yaml
```

### Connect as an MCP Server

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

### Copy-and-Paste Prompts for Your Orchestrator Agent

Open **Codex Desktop** to your target project conversation (keep it visible, not minimized), then paste any of these into Antigravity, Claude Code, or any MCP-enabled orchestrator:

#### 1. Plan first, then relay step-by-step live (Recommended)

```text
Inspect <project-path> and draft a step-by-step implementation plan.
Once I approve the plan, use the codex-relay MCP (relay_send_and_wait) to send each step's prompt visibly to my live Codex Desktop window one baton at a time.
After each turn finishes, verify the changes and run local tests; if verification fails, send the error back for rework, otherwise dispatch the next step until everything passes.
```

> Tip: For overnight unattended runs in Antigravity, prefix the prompt with `/goal` so the orchestrator keeps advancing without pausing between steps.

#### 2. Send a single live prompt and wait for completion

```text
Use codex-relay's relay_send_and_wait to send the following prompt visibly to my active Codex Desktop window and summarize the reply once finished:
"Inspect tests/ and run the test suite without modifying any code."
```

#### 3. Run a full YAML plan with local verification & checkpoint resume

```text
Turn this multi-stage task into a plan.yaml file (with verify_cmd on each step), and once I approve it, run it visibly inside my Codex Desktop window via codex-relay's relay_run_plan.
```

To resume after an interruption:

```text
Use codex-relay to resume the remaining steps from the generated .checkpoint.json file.
```

## Testing

```bash
pytest -v -p no:cacheprovider tests/
```

## License

[MIT](LICENSE)
