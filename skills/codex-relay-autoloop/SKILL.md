---
name: codex-relay-autoloop
description: >-
  Unattended multi-round Autopilot & three-branch closed-loop orchestration for Antigravity +
  codex-relay (v0.5.1): User approves ONE Goal Charter upfront -> Athlete (Codex Desktop) executes
  visibly -> Coach (Antigravity) collects objective audit + visual evidence -> Fresh Ephemeral
  Judge (zero-context read-only subagent, destroyed after each verdict) hunts new problems against
  the desired final outcome -> Coach automatically drafts Round N+1 WITHOUT pausing for per-round
  confirmation and loops until all milestones & acceptance criteria pass, deadline hits, or a
  safety guardrail stops it.
---

# codex-relay Unattended Multi-Round Autopilot Protocol (v0.5.1)

This skill enforces both **separation of powers** (the agent that writes code never grades its own
homework) and **zero-interrupt overnight autonomy** (once the user approves the upfront Goal
Charter, the loop keeps finding problems, drafting follow-up plans, executing via Codex Desktop,
and re-auditing across many rounds without waking the user up).

1. **Athlete (Codex Desktop via `codex-relay`)**: executes implementation plans visibly on screen
   (with night-mode Git branch protection, quota reset auto-resume, and approval-prompt pause).
2. **Coach (Antigravity orchestrator)**: aligns the Goal Charter once in Round 0, then runs the
   autonomous multi-round loop: objective audit -> fresh judge -> auto-replan (no user pause) ->
   dispatch next round.
3. **Fresh Ephemeral Judge (zero-context read-only subagent, destroyed after each verdict)**:
   performs blind problem discovery against the **Desired Final Outcome** and remaining
   **Milestones**, grades every user-perspective criterion strictly from observed evidence, and
   surfaces the next highest-value gaps.

## When to Activate

- The user gives a high-level direction and desired final outcome and wants Antigravity + Codex
  Desktop to **autonomously iterate for multiple rounds overnight without asking for confirmation
  between rounds**.
- The user asks Antigravity to drive Codex Desktop via `codex-relay` with independent acceptance
  auditing, milestone progression, and automatic re-planning.

## Hard Guardrails

1. **One upfront Goal Charter confirmation, then Zero-Interrupt Autopilot**:
   - In **Round 0**, align the Goal Charter with the user ONCE (Goal, Desired Final Outcome,
     Milestones, Acceptance Criteria, `min_rounds`, `max_rounds`, `stop_at` / `max_runtime_hours`,
     and explicit pre-authorization for Rounds 2..N).
   - Once confirmed and `relay_iteration_init(..., autonomous_mode=True)` is active, whenever
     `relay_record_review` returns `auto_proceed_without_user_confirmation == True`, **DO NOT stop
     to ask "Should I proceed to Round N+1?" or wait for per-round plan approval**. Immediately
     formulate Round N+1 targeting `open_gaps` & `remaining_milestones` and dispatch it to Codex.
2. **Never let the athlete or a stale judge grade acceptance**: Always initialize with
   `require_fresh_judge=True` and spawn a brand-new, zero-context read-only subagent for each
   round. Immediately terminate it via `manage_subagents(Action="kill", ConversationIds=[judge_id])`
   as soon as its verdict is recorded. Never reuse `judge_session_id`.
3. **Never stop prematurely on a superficial first pass**: Use `desired_outcome`, `milestones`, and
   `min_rounds` (e.g. `2` or `3`) so Round 1 cannot rubber-stamp `accept` just because a minimal
   happy path compiles.
4. **Never relax safety, precision, or test gates**: Do not weaken tests or thresholds to force an
   `accept`.
5. **Respect high-risk red lines**: Even in `autonomous_mode=True`, immediately pause with
   `verdict="escalate"` if a step requires deleting critical user data, force-pushing to `main`,
   deploying to production, rewriting secrets/core infra configs outside project scope, or if
   Codex Desktop pauses on an approval dialog (`paused_approval`).

## Unattended Closed-Loop Procedure

### Round 0 — One-Time Goal Charter Alignment (Only User Confirmation Needed)

1. Call `relay_doctor` and `relay_quota` to verify `cua-driver`, visible Codex Desktop window, and
   current quota headroom.
2. Propose a concise **Goal Charter** for the user to approve ONCE before stepping away:
   - **Goal & Desired Final Outcome**: concrete description of the end state the user wants.
   - **Milestones** (3–6 progressive stages, e.g., core feature -> edge cases & error handling ->
     UI/UX polish -> performance & full regression tests).
   - **User-Perspective Acceptance Criteria** (`must_pass` items across `functionality`, `ui`, `ux`,
     `performance`, `reliability`).
   - **Autopilot Bounds**: `autonomous_mode=True`, `min_rounds` (e.g. `2`–`3`), `max_rounds` (e.g.
     `8`–`15`), `target_score` (e.g. `90`), `stop_at` (e.g. `"08:00"`), `max_runtime_hours` (e.g.
     `8`), and `night_mode` Git auto-branch protection (`codex-relay/night-*`).
   - **Round 1 initial plan**.
3. Wait for the user's single confirmation (recommend `/goal` for overnight unattended execution).
4. Call `relay_iteration_init` with `autonomous_mode=True`, `require_fresh_judge=True`,
   `desired_outcome`, `milestones`, `acceptance_criteria`, `min_rounds`, `max_rounds`,
   `target_score`, `stop_at`, `max_runtime_hours`, and `notify_each_round=True`.

### Round N (N = 1, 2, ..., max_rounds) — Fully Autonomous Loop

#### Step 1 — Dispatch Round N to Athlete (Codex Desktop)

1. For Round 1, use the approved initial direction.
2. For Round 2+, **without asking the user for confirmation**, craft a focused plan directly
   addressing `open_gaps`, `failed_must_pass_criteria`, and the next item in `remaining_milestones`.
3. Write the round plan YAML (with `night_mode.enabled: true` so quota exhaustion auto-waits for
   reset and Git stays on the safe night branch) and execute via `relay_run_plan` (or sequential
   `relay_send_and_wait`).
4. If `relay_run_plan` returns `paused_approval` or `paused_quota` or `stopped_deadline`, stop the
   loop cleanly and report the pause reason & morning report path.

#### Step 2 — Objective Post-Round Audit & Visual/Runtime Evidence

1. Collect any runtime/visual evidence required by the criteria (tests, build, lint, screenshots,
   FPS/perf logs).
2. Call `relay_audit_run` with `cwd`, `checks`, `checkpoint_path`, `evidence_artifacts`, and
   `prefix=f"round_{N:02d}"`.

#### Step 3 — Fresh Ephemeral Independent Judge (Spawn -> Deep Discovery -> Destroy)

1. Call `relay_prepare_judge_brief` with `session_path`, `audit_json_path`, and `audit_md_path`.
2. Spawn a **brand-new read-only subagent** via `invoke_subagent` (`TypeName="research"`,
   `Role=f"Round {N} Independent Acceptance Judge"`, `Prompt=<judge_brief>`). Save its
   `conversationId` as `judge_session_id`.
3. Wait for its structured JSON verdict (`score`, `verdict`, `blind_issues`, `criterion_judgments`,
   `completed_milestones`, `met_criteria`, `gaps`, `next_plan_rationale`).
4. **Destroy the judge immediately**:
   `manage_subagents(Action="kill", ConversationIds=[judge_session_id])`.

#### Step 4 — Record Verdict (Auto-Notify Phone) & Immediately Continue or Stop

Call `relay_record_review` with all fields from the judge (`completed_milestones`, `blind_issues`,
`criterion_judgments`, `gaps`, `next_plan_rationale`, `judge_mode="fresh_ephemeral"`,
`judge_session_id`, `plan_path`, `checkpoint_path`, `audit_json_path`, `audit_md_path`).
*(This automatically sends a mobile progress notification via configured WeChat/Feishu channels.)*

Then branch strictly on the returned decision:
- **`auto_proceed_without_user_confirmation == True`** (i.e. `should_continue == True` and
  `autonomous_mode == True`):
  **Immediately loop back to Step 1 for Round N+1** — formulate the next round's plan from
  `open_gaps` & `remaining_milestones` and dispatch it to Codex Desktop. Do NOT pause to ask the
  user.
- **`effective_verdict == "accept"`**:
  Stop cleanly and present the final multi-round evolution report (score curve, completed
  milestones, judge IDs, Git branch diff instructions, and `report_path`).
- **`status == "stopped_deadline"` or `effective_verdict == "escalate"`**:
  Stop cleanly, present the morning summary (`stop_reason`, progress so far, remaining gaps,
  `report_path`), and leave clear resume commands for the user.
