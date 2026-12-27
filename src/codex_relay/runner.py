"""Core relay runner: dispatch -> wait completion -> local verify -> auto-rework -> checkpoint."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from codex_relay.config import RelayConfig
from codex_relay.drivers.base import DriverError, RelayDriver
from codex_relay.plan import PlanStep, RelayPlan
from codex_relay.state import (
    AttemptRecord,
    CheckpointState,
    StepRecord,
    load_checkpoint,
    render_markdown_report,
    save_checkpoint,
    utc_now_iso,
)
from codex_relay.verifier import run_verification
from codex_relay.watcher import RolloutWatcher, TurnOutcome


@dataclass
class RunSummary:
    run_id: str
    status: str
    passed_steps: int
    failed_steps: int
    total_steps: int
    thread_id: str | None
    checkpoint_path: Path
    report_path: Path
    state: CheckpointState


class RelayRunner:
    """Executes a multi-step RelayPlan visibly inside Codex Desktop with automated verification."""

    def __init__(
        self,
        driver: RelayDriver,
        watcher: RolloutWatcher,
        config: RelayConfig | None = None,
        *,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.driver = driver
        self.watcher = watcher
        self.config = config or RelayConfig()
        self._log = on_log or (lambda msg: None)

    def send_and_wait(
        self,
        prompt: str,
        *,
        thread_id: str | None = None,
        title_hint: str | None = None,
        timeout_sec: float | None = None,
        start_ack_timeout_sec: float | None = None,
    ) -> TurnOutcome:
        """Dispatch a single prompt visibly to Codex Desktop and wait for its rollout completion."""
        baseline = self.watcher.snapshot_baseline(thread_id=thread_id)
        window = self.driver.send_prompt(prompt, title_hint=title_hint)
        self._log(
            f"[dispatch] sent prompt ({len(prompt)} chars) to window='{window.title}' (pid={window.pid})"
        )
        return self.watcher.wait_for_turn_completion(
            baseline,
            thread_id=thread_id,
            timeout_sec=timeout_sec or self.config.default_step_timeout_sec,
            start_ack_timeout_sec=start_ack_timeout_sec or self.config.start_ack_timeout_sec,
            poll_interval_sec=self.config.poll_interval_sec,
            post_complete_settle_sec=self.config.post_complete_settle_sec,
            ui_busy_check=lambda: self.driver.is_busy(title_hint=title_hint),
        )

    def run_plan(
        self,
        plan: RelayPlan,
        *,
        resume_from: Path | None = None,
        thread_id: str | None = None,
        state_dir: Path | None = None,
    ) -> RunSummary:
        """Execute all pending steps in a RelayPlan with checkpointing and local verification."""
        base_dir = state_dir or self.config.resolved_state_dir(
            Path(plan.cwd) if plan.cwd else (plan.source_path.parent if plan.source_path else None)
        )
        base_dir.mkdir(parents=True, exist_ok=True)

        if resume_from is not None:
            state = load_checkpoint(resume_from)
            checkpoint_path = resume_from
            report_path = resume_from.with_name(f"{state.run_id}.report.md")
            state.status = "running"
            for step in plan.steps:
                state.steps.setdefault(step.id, StepRecord(step_id=step.id, title=step.display_title()))
        else:
            run_id = datetime.now(timezone.utc).strftime("relay_%Y%m%dT%H%M%SZ")
            checkpoint_path = base_dir / f"{run_id}.checkpoint.json"
            report_path = base_dir / f"{run_id}.report.md"
            state = CheckpointState(
                run_id=run_id,
                plan_name=plan.name,
                plan_path=str(plan.source_path) if plan.source_path else None,
                driver_name=self.driver.name,
                thread_id=thread_id or plan.thread_id,
                status="running",
                steps={
                    step.id: StepRecord(step_id=step.id, title=step.display_title())
                    for step in plan.steps
                },
            )
        if thread_id:
            state.thread_id = thread_id

        save_checkpoint(state, checkpoint_path)
        consecutive_failures = 0

        for step in plan.steps:
            rec = state.steps[step.id]
            if rec.status == "passed":
                self._log(f"[skip] step '{step.id}' already passed in checkpoint.")
                continue

            rec.status = "running"
            rec.started_at = rec.started_at or utc_now_iso()
            save_checkpoint(state, checkpoint_path)

            step_ok = self._execute_step(plan, step, state, rec, checkpoint_path)
            rec.finished_at = utc_now_iso()

            if step_ok:
                rec.status = "passed"
                consecutive_failures = 0
                save_checkpoint(state, checkpoint_path)
            else:
                rec.status = "failed"
                consecutive_failures += 1
                save_checkpoint(state, checkpoint_path)
                if step.stop_on_fail or consecutive_failures >= plan.max_consecutive_failures:
                    self._log(
                        f"[stop] halting relay after failure on step '{step.id}' "
                        f"(consecutive_failures={consecutive_failures})."
                    )
                    state.status = "failed"
                    break

        if state.status == "running":
            all_passed = all(state.steps[s.id].status == "passed" for s in plan.steps)
            state.status = "completed" if all_passed else "failed"

        save_checkpoint(state, checkpoint_path)
        report_path.write_text(render_markdown_report(state), encoding="utf-8")

        passed_count = sum(1 for s in plan.steps if state.steps[s.id].status == "passed")
        failed_count = sum(1 for s in plan.steps if state.steps[s.id].status == "failed")
        return RunSummary(
            run_id=state.run_id,
            status=state.status,
            passed_steps=passed_count,
            failed_steps=failed_count,
            total_steps=len(plan.steps),
            thread_id=state.thread_id,
            checkpoint_path=checkpoint_path,
            report_path=report_path,
            state=state,
        )

    def _execute_step(
        self,
        plan: RelayPlan,
        step: PlanStep,
        state: CheckpointState,
        rec: StepRecord,
        checkpoint_path: Path,
    ) -> bool:
        current_prompt = step.prompt
        total_attempts = 1 + step.max_retries

        for attempt_num in range(1, total_attempts + 1):
            self._log(
                f"[step {step.id}] attempt {attempt_num}/{total_attempts} ({step.display_title()})"
            )
            try:
                outcome = self.send_and_wait(
                    current_prompt,
                    thread_id=state.thread_id,
                    title_hint=plan.window_title_hint,
                    timeout_sec=step.timeout_sec,
                    start_ack_timeout_sec=step.start_ack_timeout_sec,
                )
            except DriverError as exc:
                rec.attempts.append(
                    AttemptRecord(
                        attempt=attempt_num,
                        prompt_preview=current_prompt[:160],
                        turn_status="driver_error",
                        error=str(exc),
                    )
                )
                save_checkpoint(state, checkpoint_path)
                return False

            if outcome.thread_id and not state.thread_id:
                state.thread_id = outcome.thread_id
            if outcome.rollout_path and not state.rollout_path:
                state.rollout_path = str(outcome.rollout_path)

            att = AttemptRecord(
                attempt=attempt_num,
                prompt_preview=current_prompt[:160],
                turn_status=outcome.status,
                turn_id=outcome.turn_id,
                duration_ms=outcome.duration_ms,
                elapsed_wall_sec=outcome.elapsed_wall_sec,
                tool_calls_count=outcome.tool_calls_count,
                reply_excerpt=outcome.last_agent_message[:500],
                error=outcome.abort_reason,
            )

            if outcome.status != "completed":
                rec.attempts.append(att)
                save_checkpoint(state, checkpoint_path)
                self._log(f"[step {step.id}] turn did not complete: status={outcome.status}")
                return False

            # Optional reply assertion check
            missing_tokens = [
                tok for tok in step.require_reply_contains if tok not in outcome.last_agent_message
            ]
            if missing_tokens:
                att.verify_passed = False
                att.error = f"Reply missing required markers: {missing_tokens}"
                rec.attempts.append(att)
                save_checkpoint(state, checkpoint_path)
                if attempt_num < total_attempts:
                    current_prompt = (
                        f"Your previous reply for step '{step.id}' missed required confirmation "
                        f"marker(s): {missing_tokens}. Please verify the step outcome and include them."
                    )
                    continue
                return False

            if not step.verify_cmd:
                rec.attempts.append(att)
                save_checkpoint(state, checkpoint_path)
                self._log(f"[step {step.id}] completed cleanly (no verify_cmd).")
                return True

            vres = run_verification(
                step.verify_cmd,
                cwd=step.verify_cwd or plan.cwd,
                timeout_sec=step.verify_timeout_sec,
            )
            att.verify_passed = vres.passed
            att.verify_exit_code = vres.exit_code
            att.verify_excerpt = vres.error_excerpt(1000) if not vres.passed else vres.stdout_tail[-300:]
            rec.attempts.append(att)
            save_checkpoint(state, checkpoint_path)

            if vres.passed:
                self._log(f"[step {step.id}] local verification PASSED ({vres.duration_sec:.1f}s).")
                return True

            self._log(
                f"[step {step.id}] verification FAILED (exit={vres.exit_code}); "
                f"attempt {attempt_num}/{total_attempts}."
            )
            if attempt_num < total_attempts:
                current_prompt = step.retry_prompt_template.format(
                    step_id=step.id,
                    title=step.display_title(),
                    exit_code=vres.exit_code,
                    verify_cmd=step.verify_cmd,
                    error_excerpt=vres.error_excerpt(2000),
                )
        return False
