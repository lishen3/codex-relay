# codex-relay

English | [简体中文](README.md) · **[Linux Guide](docs/LINUX.md)** | **[Windows Guide](docs/WINDOWS.md)**

**Codex Relay — Let Codex keep working while you get some sleep.**

Queue your multi-step tasks before bed: `codex-relay` drives your live Codex Desktop window step by step, runs local verification tests, automatically feeds errors back for rework, **sleeps until native Codex quota reset timestamps and auto-resumes**, pauses immediately on approval prompts with mobile notifications (Feishu / WeCom / WeChat / Telegram / Webhook), and leaves a morning briefing ready when you wake up.

> Under the hood: a **real-time visible desktop relay & autonomous review/re-plan orchestrator** for Codex Desktop — featuring strict turn/session binding over `~/.codex/sessions/*.jsonl`, fingerprinted checkpoint resume, stagnant-rework early stopping, objective audit bundles, and fresh ephemeral judge acceptance guardrails.

## Why `codex-relay`?

When running long, multi-stage engineering projects in Codex Desktop:
1. **Manual babysitting**: Codex stops after each milestone and waits for the next prompt.
2. **Headless MCP lacks live UI visibility**: Background MCP sessions do not stream live inside the Codex Desktop UI and can hold exclusive writer locks (`open in another app`).
3. **Naive GUI macros misfire**: Guessing completion with fixed `sleep` timers sends prompts mid-thought or mid-build and corrupts the session.

`codex-relay` combines **visible GUI dispatch** with **deterministic rollout-log completion detection**:

```mermaid
flowchart LR
    Plan["Multi-Step Plan<br/>(Orchestrator AI / YAML)"] --> Runner["RelayRunner State Machine"]
    Runner -->|"1. Visible GUI input<br/>(cua-driver AX + clipboard)"| Desktop["Codex Desktop Window<br/>Live streaming execution"]
    Desktop -->|"2. Appends native turn events"| Rollout["~/.codex/sessions/**/rollout-*.jsonl"]
    Rollout -->|"3. Read-only watch task_started / task_complete"| Watcher["RolloutWatcher"]
    Watcher -->|"4. Structured reply & timing"| Runner
    Runner -->|"5. Per-step verify_cmd"| Verify["Local Verifier (pytest / build / lint)"]
    Verify -->|"Fail: auto-send error excerpt for rework"| Runner
    Verify -->|"Round complete"| Audit["AuditBundle Collector<br/>(git diff + checks + checkpoint)"]
    Audit -->|"6. Independent completion review (0-100)"| Review["Orchestrator Review / review_cmd"]
    Review -->|"Below target & within guardrails:<br/>re-plan next round from open gaps"| Plan
    Review -->|"Accepted / Guardrail stop"| Done["Multi-Round Evolution Report"]
```

## Key Features

- **Visible real-time dispatch with zero writer-lock conflicts**: Locates the Codex Desktop window and composer input via [`cua-driver`](https://cua.ai/docs/cua-driver) accessibility trees (with adaptive long-chat retry) and pastes Unicode/multi-line prompts cleanly.
- **Dual-signal completion detection**: Snapshots `RolloutBaseline` across all known rollout file sizes before sending (zero stale replay when resuming older threads), then resolves on `event_msg:task_complete` / `turn_aborted`.
- **Per-step verification & rework**: Run any `verify_cmd` after each step with bounded auto-rework retries.
- **v0.4.0 Three-Branch Final Acceptance & Fresh Ephemeral Judge (`Athlete / Coach / Judge`)**:
  - **User-Perspective Acceptance Criteria** (`acceptance.py`): structured criteria across `ui/ux/performance/functionality/reliability/docs` with `must_pass` veto semantics.
  - **Objective Audit + Visual Artifacts** (`codex-relay audit` / `relay_audit_run`): captures `git diff`, local checks, checkpoint summary, plus attached screenshots/FPS logs (`evidence_artifacts`).
  - **Zero-Bias Fresh Ephemeral Judge** (`relay_prepare_judge_brief` / `codex-relay judge-brief`): strips developer logs and self-reports, runs Phase A blind discovery + Phase B rubric judging + Phase C prior failed-item check (preventing aesthetic oscillation), and enforces non-reuse of `judge_session_id` across rounds (6 guardrails total).
  - **Bundled Antigravity Skill**: install [skills/codex-relay-autoloop/SKILL.md](skills/codex-relay-autoloop/SKILL.md) into `~/.gemini/config/skills/codex-relay-autoloop/SKILL.md` so Antigravity automatically spawns and destroys a fresh independent judge subagent for every acceptance round.
- **v0.5.1 Unattended Multi-Round Autopilot (`autonomous_mode`)**:
  - Approve **one** upfront Goal Charter (`desired_outcome`, `milestones`, `min_rounds`, `max_rounds`, `stop_at`), then let the orchestrator automatically audit -> run a fresh judge to hunt the next highest-value gaps -> **auto-draft Round N+1 without pausing for user confirmation** -> dispatch to Codex Desktop -> send per-round mobile progress notifications until all milestones & acceptance criteria pass or the morning cutoff is reached.
- **v0.5.0 Unattended Overnight Suite (`night_mode` + Quota Auto-Resume + Mobile Notifications)**:
  - **Quota Reset Auto-Resume**: Reads native Codex `token_count.rate_limits.resets_at` timestamps (with UI/text fallback), persists `waiting_quota` state, sleeps without polluting chat history, and resumes automatically after reset (`codex-relay quota` / MCP `relay_quota`).
  - **Night Mode Guardrails**: Enforces overnight `stop_at` / `max_runtime_hours` deadlines, auto-branches off protected `main`/`master` into `codex-relay/night-*`, pauses immediately when Codex Desktop displays an approval prompt, and generates `morning_report.md` (see [examples/night_mode_plan.yaml](examples/night_mode_plan.yaml)).
  - **Zero-Dependency Mobile Notifications**: Built-in Feishu Interactive cards, WeCom Markdown, ServerChan (WeChat), Telegram, DingTalk, and generic webhooks (`codex-relay notify-test`).
- **CLI + Zero-dependency stdio MCP Server** (11 tools total).

## Platform Editions (Dedicated Linux & Windows Drivers)

Starting in `v0.3.0`, platform-specific desktop drivers, installers, and MCP configs are cleanly separated (`--platform auto|linux|windows` or `CODEX_RELAY_PLATFORM`):

- **Linux (`linux-cua`)**: X11 + AT-SPI2 — see [docs/LINUX.md](docs/LINUX.md) and [examples/mcp_config.linux.json](examples/mcp_config.linux.json).
- **Windows (`windows-cua`)**: Windows 10/11 UI Automation (`Edit`/`TextBox`/`Document`, `.exe` normalization, WinGet/LocalAppData lookup, PowerShell installer `scripts/windows/install.ps1`) — see [docs/WINDOWS.md](docs/WINDOWS.md) and [examples/mcp_config.windows.json](examples/mcp_config.windows.json).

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

#### 1. Autonomous Review & Re-Plan Closed Loop (Highest Completion Quality — Recommended)

```text
Drive <project-path> to achieve <goal> with high production quality using codex-relay's closed-loop review workflow:
1. Initialize an iteration session via relay_iteration_init with concrete acceptance criteria, target_score=88, and max_rounds=4.
2. Draft Round 1's plan (wait for my approval), then dispatch it visibly to my live Codex Desktop window via relay_run_plan / relay_send_and_wait.
3. After each round completes, collect objective evidence with relay_audit_run (git diff + local tests), review the real code and test output, and score completion via relay_record_review.
4. While below target and within guardrails, autonomously formulate a targeted follow-up plan for the open gaps and run the next round until accepted, then summarize the multi-round evolution report.
```

> Tip: Copy `skills/codex-relay-autoloop/SKILL.md` into `~/.gemini/config/skills/codex-relay-autoloop/SKILL.md` so Antigravity activates this protocol automatically. Prefix with `/goal` for unattended overnight runs.

#### 2. Plan first, then relay step-by-step live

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
