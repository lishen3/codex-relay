---
name: codex-relay-autoloop
description: >-
  Autonomous Plan -> Execute (Codex Desktop via codex-relay) -> Objective Audit -> Review & Score ->
  Re-Plan closed-loop workflow for Antigravity orchestrators. Activate whenever the user wants
  Antigravity to drive Codex Desktop visibly through codex-relay AND autonomously audit completion
  quality, identify gaps, and re-plan additional rounds until achieving high completion quality.
---

# codex-relay Autonomous Review & Re-Plan Loop

This skill defines the standard closed-loop orchestration protocol for combining **Antigravity**
(planning, independent code/evidence auditing, scoring, and re-planning) with **Codex Desktop**
(visible real-time execution driven by `codex-relay`).

## When to Activate

- The user asks Antigravity to drive Codex Desktop via `codex-relay` and **autonomously review
  completion quality and formulate follow-up plans** until reaching a high-quality result.
- The user wants unattended or multi-round iterative refinement (e.g., prototype -> polish -> edge
  cases -> tests & docs -> final audit).

## Hard Guardrails

1. **Never trust self-reports alone**: After every execution round, ALWAYS collect objective
   evidence via `relay_audit_run` (git diff, local test/build/lint matrix, checkpoint summary) and
   inspect critical changed files yourself before scoring.
2. **Never relax safety or quality gates**: Do not weaken tests, lint rules, precision/safety
   thresholds, or skip required checks just to push the score above `target_score`.
3. **Respect user authorization boundaries**: Before executing destructive operations (deleting
   files, force-pushing, rewriting core infra configs, pushing to protected branches), pause with
   `verdict="escalate"` and request explicit confirmation.
4. **Anti-loop discipline**: Always initialize an iteration session with explicit `target_score`
   (default `85`), `max_rounds` (default `4`), and stagnation guard (`stagnation_limit=2`,
   `min_score_delta=3`). Never bypass guardrail overrides returned by `relay_record_review`.

## Closed-Loop Execution Procedure

### Step 0 — Preflight & Session Init

1. Call `relay_doctor` to verify `cua-driver` and a visible Codex Desktop window.
2. Clarify the high-level `goal`, target `cwd`, and concrete `acceptance_criteria` (typically 4–6
   measurable criteria covering correctness, edge cases, test coverage, code cleanliness, and
   docs/UX).
3. Call `relay_iteration_init` with `goal`, `cwd`, `acceptance_criteria`, `target_score`, and
   `max_rounds`. Save the returned `session_path` and `report_path`.

### Step 1 — Plan & Dispatch Round N

1. Formulate a focused, actionable plan for Round N (either a multi-step YAML plan passed to
   `relay_run_plan`, or sequential atomic prompts via `relay_send_and_wait`).
2. Keep prompts scoped to specific files, concrete acceptance criteria, and local verification
   commands. Avoid dumping an entire multi-hour project into a single monolithic prompt.
3. For Round 2+, **explicitly target the `open_gaps` from Round N-1** rather than repeating broad
   instructions.

### Step 2 — Objective Post-Round Audit

1. Immediately after Round N finishes in Codex Desktop, call `relay_audit_run` with:
   - `cwd`: target repository path;
   - `checks`: required verification commands (unit tests, build, linter, smoke check);
   - `checkpoint_path`: checkpoint from `relay_run_plan` (if used);
   - `prefix`: `round_0N`.
2. Read the returned `git_diff_stat`, `git_diff_excerpt`, failed check excerpts, and any key
   modified files directly.

### Step 3 — Independent Completion Review & Scoring

Evaluate completion objectively on a `0–100` rubric against `acceptance_criteria`:
- **0–59**: Core requirements missing or required checks failing.
- **60–74**: Main path works, but notable edge cases, tests, or code-quality gaps remain.
- **75–84**: Solid implementation and passing tests, with remaining polish/robustness opportunities.
- **85–94**: High completion quality — all required checks green, edge cases covered, clean diff,
  clear docs.
- **95–100**: Exceptional, release-ready quality with zero open actionable gaps.

Call `relay_record_review` with:
- `session_path`
- `score`, `verdict` (`"accept"` | `"replan"` | `"escalate"`)
- `summary`, `met_criteria`, `gaps` (concrete, file/behavior-level items)
- `next_plan_rationale` (when `"replan"`)
- `plan_path`, `checkpoint_path`, `audit_json_path`, `audit_md_path`

### Step 4 — Branch on `relay_record_review` Decision

- If `should_continue == True` (`recommended_action == "replan_and_run_next_round"`):
  - Immediately design Round N+1's targeted improvement plan addressing `open_gaps`, and loop back
    to **Step 1** without stalling to ask "continue?" (unless a high-risk action requires user
    authorization).
- If `effective_verdict == "accept"`:
  - Stop iterating and present a concise final report showing the Round 1 -> Round N score
    progression, closed gaps, verification results, and link to `report_path`.
- If `effective_verdict == "escalate"` (due to `max_rounds_reached`, `stagnation_detected`, or
  human decision needed):
  - Stop cleanly, explain the `guardrail_override` / `stop_reason`, list remaining `open_gaps`, and
    offer clear next options to the user.
