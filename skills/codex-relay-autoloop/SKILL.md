---
name: codex-relay-autoloop
description: >-
  Three-branch autonomous closed-loop orchestration for Antigravity + codex-relay:
  Athlete (Codex Desktop) executes visibly -> Coach (Antigravity) collects objective audit +
  visual evidence -> Fresh Ephemeral Judge (zero-context read-only subagent, destroyed after
  each verdict) performs blind problem discovery & user-perspective acceptance judging ->
  Coach re-plans until accepted under 6 guardrails.
---

# codex-relay Autonomous Execution & Fresh Ephemeral Judge Loop (v0.4.0)

This skill enforces strict **separation of powers** so the agent that writes code never grades its
own homework:

1. **Athlete (Codex Desktop via `codex-relay`)**: executes implementation plans visibly on screen.
2. **Coach (Antigravity orchestrator)**: defines user-perspective criteria, prepares round plans,
   collects objective evidence, and formulates follow-up plans from judge findings.
3. **Fresh Ephemeral Judge (zero-context read-only subagent, destroyed after each verdict)**:
   performs blind problem discovery first, then grades every user-perspective criterion strictly
   from observed code, test results, and runtime/UI screenshots.

## When to Activate

- The user asks Antigravity to drive Codex Desktop via `codex-relay` and autonomously verify
  completion quality, re-plan improvements, and run a final independent acceptance check.
- The user wants high end-user polish (UI layout, wrapping, overflow, frame rate, smoothness,
  clarity, or strict engineering reliability) via an accept -> fix -> re-accept loop.

## Hard Guardrails

1. **Never let the athlete or a stale judge grade final acceptance**: Always initialize with
   `require_fresh_judge=True` (default in MCP) and spawn a brand-new, zero-context read-only
   subagent for each acceptance round.
2. **Destroy the judge immediately after its verdict**: After receiving the judge's JSON verdict,
   ALWAYS terminate it (`manage_subagents(Action="kill", ConversationIds=[judge_id])`) so every
   subsequent round starts with a completely fresh judge. Never reuse `judge_session_id`.
3. **Prevent subjective oscillation**: Keep the user-perspective `acceptance_criteria` fixed across
   rounds. Use `relay_prepare_judge_brief` so Round N+1's fresh judge receives ONLY the objective
   audit snapshot + fixed rubric + prior round's failed items (never developer chat logs).
4. **Never relax safety, precision, or test gates**: Never weaken tests or thresholds to force an
   `accept`.
5. **Respect authorization boundaries**: Pause with `verdict="escalate"` before destructive file
   deletions, core config rewrites, or pushing to protected branches without user consent.

## Closed-Loop Execution Procedure

### Step 0 — Preflight, Blind Discovery & User-Perspective Acceptance Rubric

1. Call `relay_doctor` to verify `cua-driver` (`windows-cua` or `linux-cua`) and a visible Codex
   Desktop window.
2. **Optional Blind Baseline Discovery**: Before editing code on an existing project, dispatch a
   read-only diagnostic prompt (or inspect directly) to test whether the AI can independently
   identify existing bugs, UI/UX flaws, jitter, overflow, or architectural gaps.
3. **Define concrete user-perspective `acceptance_criteria`** (structured dicts with `id`,
   `category` in `ui/ux/performance/functionality/reliability/docs`, `description`,
   `verification_hint`, and `must_pass: true/false`), e.g.:
   - `ui-01` (`ui`, `must_pass=true`): "No text overflow or clipping at 1280x720; buttons wrap cleanly."
   - `ux-01` (`ux`, `must_pass=true`): "Scrolling and interactions feel smooth with no visible jitter."
   - `func-01` (`functionality`, `must_pass=true`): "Core workflow completes end-to-end with clear error messages."
4. Call `relay_iteration_init` with `goal`, `cwd`, `acceptance_criteria`, `require_fresh_judge=True`,
   `target_score` (default `85` or `88`), and `max_rounds` (default `4`).

### Step 1 — Plan & Dispatch Round N to Athlete (Codex Desktop)

1. Formulate a focused plan for Round N (for Round 2+, target `open_gaps` and `failed_must_pass_criteria`
   from Round N-1).
2. Dispatch visibly to Codex Desktop via `relay_run_plan` or sequential `relay_send_and_wait`.

### Step 2 — Objective Audit & Visual/Runtime Evidence Collection

1. After Codex finishes Round N, collect any runtime/visual evidence needed by your rubric:
   - For web/UI/desktop apps: capture screenshots, FPS/perf traces, or DOM snapshots using the
     browser/chrome-devtools/cua-driver tools.
   - For backend/algorithm/robotics projects: run the local build, test suite, or headless sim.
2. Call `relay_audit_run` with:
   - `cwd`: target workspace;
   - `checks`: required verification commands;
   - `checkpoint_path`: checkpoint from `relay_run_plan` (if used);
   - `evidence_artifacts`: list of screenshot/log/report paths captured above;
   - `prefix`: `round_0N`.

### Step 3 — Fresh Ephemeral Independent Judge (Spawn -> Judge -> Destroy)

1. Call `relay_prepare_judge_brief` with `session_path`, `audit_json_path`, and `audit_md_path`.
   This builds a zero-bias prompt containing Phase A (blind problem discovery), Phase B (user-
   perspective rubric), and Phase C (prior failed-item regression check).
2. Spawn a **brand-new read-only subagent** via `invoke_subagent` (e.g., `TypeName="research"`,
   `Role="Round N Independent Acceptance Judge"`, `Prompt=<judge_brief>`). Note its returned
   `conversationId` as `judge_session_id`.
   *(If visual inspection of a live web app is required, capture screenshots first and stage them
   for read-only inspection, or use a dedicated fresh browser check before recording artifacts.)*
3. Wait for the judge subagent's structured JSON verdict (`score`, `verdict`, `blind_issues`,
   `criterion_judgments`, `met_criteria`, `gaps`, `next_plan_rationale`).
4. **Destroy the judge immediately**: call `manage_subagents(Action="kill", ConversationIds=[judge_session_id])`
   so it cannot carry bias into future rounds.

### Step 4 — Record Verdict Under 6 Guardrails & Branch

Call `relay_record_review` with:
- `session_path`
- `score`, `verdict`, `summary`
- `judge_mode="fresh_ephemeral"`, `judge_session_id=<the killed subagent's conversationId>`
- `blind_issues`, `criterion_judgments`, `met_criteria`, `gaps`, `next_plan_rationale`
- `plan_path`, `checkpoint_path`, `audit_json_path`, `audit_md_path`

Then follow the returned decision:
- `should_continue == True` (`recommended_action == "replan_and_run_next_round"`):
  Immediately craft Round N+1's plan addressing every failed `must_pass` criterion, `critical`
  blind issue, and remaining gap, then loop back to **Step 1**.
- `effective_verdict == "accept"`:
  Stop iterating and present the multi-round evolution table, fresh judge IDs per round, closed
  gaps, and link to `report_path`.
- `effective_verdict == "escalate"`:
  Stop cleanly, explain `guardrail_override` / `stop_reason`, list remaining `open_gaps`, and
  ask the user how to proceed.
