"""Core relay runner: dispatch -> wait completion -> local verify -> auto-rework -> checkpoint."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import subprocess
import time
from typing import Callable

from codex_relay.config import RelayConfig
from codex_relay.drivers.base import DriverError, RelayDriver
from codex_relay.night_mode import (
    NightModeConfig,
    ensure_safe_night_branch,
    render_morning_report,
    resolve_deadline_epoch,
)
from codex_relay.notifier import NotificationEvent, Notifier
from codex_relay.plan import PlanStep, RelayPlan
from codex_relay.recovery import (
    CATEGORY_AMBIGUOUS_SESSION,
    CATEGORY_APPROVAL_REQUIRED,
    CATEGORY_QUOTA_EXHAUSTED,
    CATEGORY_SESSION_LOCKED,
    CATEGORY_TRANSIENT_NETWORK,
    classify_failure,
    compute_quota_wait_plan,
)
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
    morning_report_path: Path | None = None
    pause_reason: str | None = None
    quota_waits_count: int = 0
    git_branch: str | None = None


class RelayRunner:
    """Executes a multi-step RelayPlan visibly inside Codex Desktop with automated verification."""

    def __init__(
        self,
        driver: RelayDriver,
        watcher: RolloutWatcher,
        config: RelayConfig | None = None,
        *,
        notifier: Notifier | None = None,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.driver = driver
        self.watcher = watcher
        self.config = config or RelayConfig()
        self.notifier = notifier
        self._clock = clock_fn or time.time
        self._sleep = sleep_fn or time.sleep
        self._log = on_log or (lambda msg: None)

    def send_and_wait(
        self,
        prompt: str,
        *,
        thread_id: str | None = None,
        title_hint: str | None = None,
        cwd_hint: str | None = None,
        strict_cwd: bool = False,
        timeout_sec: float | None = None,
        start_ack_timeout_sec: float | None = None,
        pause_on_approval: bool = False,
        ui_poll_interval_sec: float = 5.0,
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
            cwd_hint=cwd_hint,
            prompt_hint=prompt,
            strict_cwd=strict_cwd,
            timeout_sec=timeout_sec or self.config.default_step_timeout_sec,
            start_ack_timeout_sec=start_ack_timeout_sec or self.config.start_ack_timeout_sec,
            poll_interval_sec=self.config.poll_interval_sec,
            post_complete_settle_sec=self.config.post_complete_settle_sec,
            ui_busy_check=lambda: self.driver.is_busy(title_hint=title_hint),
            ui_state_check=lambda: self.driver.inspect_ui_state(title_hint=title_hint),
            ui_poll_interval_sec=ui_poll_interval_sec,
            pause_on_approval=pause_on_approval,
        )

    def run_plan(
        self,
        plan: RelayPlan,
        *,
        resume_from: Path | None = None,
        thread_id: str | None = None,
        state_dir: Path | None = None,
        night_mode: NightModeConfig | None = None,
        notifier: Notifier | None = None,
    ) -> RunSummary:
        """Execute all pending steps in a RelayPlan with checkpointing, night-mode guardrails, and quota recovery."""
        base_dir = state_dir or self.config.resolved_state_dir(
            Path(plan.cwd) if plan.cwd else (plan.source_path.parent if plan.source_path else None)
        )
        base_dir.mkdir(parents=True, exist_ok=True)
        step_fingerprints = plan.step_fingerprints()

        nm = night_mode if night_mode is not None else plan.night_mode
        active_notifier = notifier or self.notifier or (
            Notifier(plan.notifications, on_log=self._log) if plan.notifications.has_any_channel() else None
        )

        if resume_from is not None:
            state = load_checkpoint(resume_from)
            checkpoint_path = resume_from
            report_path = resume_from.with_name(f"{state.run_id}.report.md")
            state.status = "running"
            state.pause_reason = None
            for step in plan.steps:
                fp = step_fingerprints[step.id]
                if step.id not in state.steps:
                    state.steps[step.id] = StepRecord(
                        step_id=step.id,
                        title=step.display_title(),
                        fingerprint=fp,
                    )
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
                night_mode_enabled=bool(nm.enabled),
                steps={
                    step.id: StepRecord(
                        step_id=step.id,
                        title=step.display_title(),
                        fingerprint=step_fingerprints[step.id],
                    )
                    for step in plan.steps
                },
            )
        if thread_id:
            state.thread_id = thread_id
        if nm.enabled:
            state.night_mode_enabled = True

        # Night-mode Git branch safety net: automatically switch off protected branches (main/master).
        if nm.enabled and nm.git_branch_guard and plan.cwd:
            guard = ensure_safe_night_branch(
                plan.cwd,
                protected_branches=nm.protected_branches,
                branch_prefix=nm.branch_prefix,
                now=datetime.fromtimestamp(self._clock()).astimezone(),
            )
            if guard.is_git_repo:
                state.git_branch = guard.active_branch
                state.git_base_branch = state.git_base_branch or guard.original_branch
                state.git_base_commit = state.git_base_commit or guard.base_commit
                self._log(f"[night-mode] {guard.message}")

        deadline_epoch, deadline_label = resolve_deadline_epoch(
            nm,
            started_at=datetime.fromtimestamp(self._clock()).astimezone(),
        )
        if deadline_epoch is not None:
            deadline_iso = datetime.fromtimestamp(deadline_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._log(f"[night-mode] active deadline: {deadline_iso} ({deadline_label})")

        save_checkpoint(state, checkpoint_path)
        consecutive_failures = 0

        for step in plan.steps:
            rec = state.steps[step.id]
            expected_fp = step_fingerprints[step.id]
            if rec.status == "passed":
                if rec.fingerprint == expected_fp:
                    self._log(f"[skip] step '{step.id}' already passed in checkpoint (fingerprint matched).")
                    continue
                self._log(
                    f"[invalidate] step '{step.id}' definition or upstream dependency changed; re-running."
                )
                rec.status = "pending"
                rec.finished_at = None

            # Enforce night-mode deadline before starting the next step.
            if deadline_epoch is not None and self._clock() >= deadline_epoch:
                state.status = "stopped_deadline"
                state.pause_reason = f"Reached configured night_mode deadline ({deadline_label})."
                self._log(f"[night-mode] {state.pause_reason}")
                break

            # Pre-step soft/hard quota check when enabled.
            if nm.enabled and (nm.pause_at_used_percent is not None or nm.pause_on_budget_limit):
                latest_q = self.watcher.read_latest_quota(thread_id=state.thread_id)
                if latest_q is not None:
                    state.last_quota = latest_q.to_dict()
                    if latest_q.is_exhausted(
                        soft_percent=nm.pause_at_used_percent,
                        respect_budget_limit=nm.pause_on_budget_limit,
                    ):
                        waited_ok = self._handle_quota_wait(
                            plan=plan,
                            step=step,
                            state=state,
                            checkpoint_path=checkpoint_path,
                            nm=nm,
                            notifier=active_notifier,
                            reset_at_epoch=latest_q.next_reset_epoch(
                                now_epoch=self._clock(),
                                soft_percent=nm.pause_at_used_percent,
                            ),
                            quota_reason=f"Pre-step quota threshold reached: {latest_q.summary_text()}",
                            deadline_epoch=deadline_epoch,
                            quota_attempt=1,
                        )
                        if not waited_ok:
                            break

            rec.title = step.display_title()
            rec.fingerprint = expected_fp
            rec.status = "running"
            rec.started_at = rec.started_at or utc_now_iso()
            save_checkpoint(state, checkpoint_path)

            step_ok = self._execute_step(
                plan,
                step,
                state,
                rec,
                checkpoint_path,
                nm=nm,
                notifier=active_notifier,
                deadline_epoch=deadline_epoch,
                deadline_label=deadline_label,
            )
            rec.finished_at = utc_now_iso()

            if step_ok:
                rec.status = "passed"
                consecutive_failures = 0
                save_checkpoint(state, checkpoint_path)
            else:
                if state.status in ("paused_approval", "paused_quota", "paused_ambiguous", "stopped_deadline"):
                    rec.status = "pending"
                    save_checkpoint(state, checkpoint_path)
                    break

                rec.status = "failed"
                consecutive_failures += 1
                save_checkpoint(state, checkpoint_path)
                self._notify(
                    active_notifier,
                    NotificationEvent(
                        event_type="step_failed",
                        level="error",
                        title=f"Codex Relay 步骤失败：{step.display_title()}",
                        plan_name=plan.name,
                        progress=self._progress_str(plan, state),
                        summary=(rec.attempts[-1].error if rec.attempts and rec.attempts[-1].error else "本地验收未通过"),
                        details={"步骤 ID": step.id, "尝试次数": len(rec.attempts)},
                    ),
                )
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

        morning_report_path: Path | None = None
        if nm.enabled and nm.generate_morning_report:
            morning_report_path = checkpoint_path.with_name(f"{state.run_id}.morning_report.md")
            state.morning_report_path = str(morning_report_path)

        save_checkpoint(state, checkpoint_path)
        report_path.write_text(render_markdown_report(state), encoding="utf-8")
        if morning_report_path is not None:
            morning_report_path.write_text(
                render_morning_report(state, cwd=plan.cwd, checkpoint_path=checkpoint_path),
                encoding="utf-8",
            )

        passed_count = sum(1 for s in plan.steps if state.steps[s.id].status == "passed")
        failed_count = sum(1 for s in plan.steps if state.steps[s.id].status == "failed")
        rework_count = sum(max(0, len(state.steps[s.id].attempts) - 1) for s in plan.steps)

        finish_level = "success" if state.status == "completed" else (
            "warning" if state.status.startswith("paused_") or state.status == "stopped_deadline" else "error"
        )
        finish_titles = {
            "completed": f"Codex Relay 任务全部完成：{plan.name}",
            "paused_approval": f"Codex Relay 等待人工审批：{plan.name}",
            "paused_quota": f"Codex Relay 额度受限已暂停：{plan.name}",
            "paused_ambiguous": f"Codex Relay 多会话歧义已暂停：{plan.name}",
            "stopped_deadline": f"Codex Relay 到点自动收尾：{plan.name}",
            "failed": f"Codex Relay 任务中止（失败）：{plan.name}",
        }
        self._notify(
            active_notifier,
            NotificationEvent(
                event_type="finished",
                level=finish_level,
                title=finish_titles.get(state.status, f"Codex Relay 运行结束：{plan.name}"),
                plan_name=plan.name,
                progress=f"已完成 {passed_count}/{len(plan.steps)} 项任务（失败 {failed_count}）",
                summary=state.pause_reason or f"最终状态：{state.status}",
                details={
                    "自动返工": f"{rework_count} 次",
                    "额度等待": f"{len(state.quota_waits)} 次",
                    "托管分支": state.git_branch or "-",
                    "报告路径": str(morning_report_path or report_path),
                },
            ),
        )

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
            morning_report_path=morning_report_path,
            pause_reason=state.pause_reason,
            quota_waits_count=len(state.quota_waits),
            git_branch=state.git_branch,
        )

    def _progress_str(self, plan: RelayPlan, state: CheckpointState) -> str:
        passed = sum(1 for s in plan.steps if state.steps[s.id].status == "passed")
        return f"已完成 {passed}/{len(plan.steps)} 项任务"

    def _notify(self, notifier: Notifier | None, event: NotificationEvent) -> None:
        if notifier is not None:
            notifier.notify(event)

    def _handle_quota_wait(
        self,
        *,
        plan: RelayPlan,
        step: PlanStep,
        state: CheckpointState,
        checkpoint_path: Path,
        nm: NightModeConfig,
        notifier: Notifier | None,
        reset_at_epoch: int | None,
        quota_reason: str,
        deadline_epoch: float | None,
        quota_attempt: int,
    ) -> bool:
        now_ts = self._clock()
        decision = compute_quota_wait_plan(
            reset_at_epoch=reset_at_epoch,
            now_epoch=now_ts,
            buffer_sec=nm.quota_resume_buffer_sec,
            max_wait_hours=nm.max_quota_wait_hours,
            deadline_epoch=deadline_epoch,
            attempt_index=quota_attempt,
        )
        wait_entry = {
            "step_id": step.id,
            "started_at": utc_now_iso(),
            "reason": quota_reason,
            "decision_reason": decision.reason,
            "wait_seconds": round(decision.wait_seconds, 1),
            "resume_at": decision.resume_at_iso(),
            "used_exact_reset": decision.used_exact_reset,
            "outcome": "waiting" if decision.should_wait else "paused",
        }
        state.quota_waits.append(wait_entry)

        if not decision.should_wait:
            state.status = "paused_quota"
            state.pause_reason = f"{quota_reason} ({decision.reason})"
            save_checkpoint(state, checkpoint_path)
            self._log(f"[quota] pausing cleanly: {state.pause_reason}")
            self._notify(
                notifier,
                NotificationEvent(
                    event_type="paused",
                    level="warning",
                    title=f"Codex Relay 额度不足已暂停：{plan.name}",
                    plan_name=plan.name,
                    progress=self._progress_str(plan, state),
                    summary=state.pause_reason,
                    details={"当前步骤": step.display_title()},
                ),
            )
            return False

        state.status = "waiting_quota"
        state.pause_reason = (
            f"{quota_reason}; waiting {decision.wait_seconds / 60.0:.1f} min until {decision.resume_at_iso()}"
        )
        save_checkpoint(state, checkpoint_path)
        self._log(
            f"[quota] waiting {decision.wait_seconds:.0f}s ({decision.reason}) until {decision.resume_at_iso()} ..."
        )
        self._notify(
            notifier,
            NotificationEvent(
                event_type="quota_wait",
                level="warning",
                title=f"Codex Relay 额度不足，进入自动等待：{plan.name}",
                plan_name=plan.name,
                progress=self._progress_str(plan, state),
                summary=quota_reason,
                details={
                    "当前步骤": step.display_title(),
                    "预计等待": f"{decision.wait_seconds / 60.0:.1f} 分钟",
                    "预计恢复": decision.resume_at_iso() or "-",
                },
            ),
        )
        self._sleep(decision.wait_seconds)
        wait_entry["outcome"] = "resumed"
        wait_entry["resumed_at"] = utc_now_iso()
        state.status = "running"
        state.pause_reason = None
        save_checkpoint(state, checkpoint_path)
        self._log(f"[quota] wait completed; resuming step '{step.id}'.")
        self._notify(
            notifier,
            NotificationEvent(
                event_type="quota_resumed",
                level="info",
                title=f"Codex Relay 额度已恢复，继续执行：{plan.name}",
                plan_name=plan.name,
                progress=self._progress_str(plan, state),
                summary=f"继续执行步骤：{step.display_title()}",
            ),
        )
        return True

    def _execute_step(
        self,
        plan: RelayPlan,
        step: PlanStep,
        state: CheckpointState,
        rec: StepRecord,
        checkpoint_path: Path,
        *,
        nm: NightModeConfig,
        notifier: Notifier | None,
        deadline_epoch: float | None,
        deadline_label: str | None,
    ) -> bool:
        current_prompt = step.prompt
        effective_retries = step.max_retries
        if nm.enabled and nm.max_retries_per_step is not None:
            effective_retries = min(effective_retries, nm.max_retries_per_step)
        total_attempts = 1 + effective_retries
        seen_diff_fps: set[str] = set()
        last_err_fp: str | None = None
        last_diff_fp: str | None = None
        work_cwd = step.verify_cwd or plan.cwd

        rework_attempt = 1
        quota_waits_this_step = 0
        transient_retries_this_step = 0
        max_transient = nm.transient_max_retries if nm.enabled else 1
        max_quota_waits_per_step = 4

        while rework_attempt <= total_attempts:
            if deadline_epoch is not None and self._clock() >= deadline_epoch:
                state.status = "stopped_deadline"
                state.pause_reason = f"Reached configured night_mode deadline ({deadline_label})."
                return False

            self._log(
                f"[step {step.id}] attempt {rework_attempt}/{total_attempts} ({step.display_title()})"
            )
            try:
                outcome = self.send_and_wait(
                    current_prompt,
                    thread_id=state.thread_id,
                    title_hint=plan.window_title_hint,
                    cwd_hint=work_cwd,
                    timeout_sec=step.timeout_sec,
                    start_ack_timeout_sec=step.start_ack_timeout_sec,
                    pause_on_approval=nm.pause_on_approval if nm.enabled else False,
                    ui_poll_interval_sec=nm.ui_poll_interval_sec,
                )
            except DriverError as exc:
                err_str = str(exc)
                rec.attempts.append(
                    AttemptRecord(
                        attempt=len(rec.attempts) + 1,
                        prompt_preview=current_prompt[:160],
                        turn_status="driver_error",
                        error=err_str,
                    )
                )
                save_checkpoint(state, checkpoint_path)
                diag = classify_failure(
                    turn_status="driver_error",
                    error_text=err_str,
                    now_epoch=self._clock(),
                )
                if (
                    diag.category in (CATEGORY_SESSION_LOCKED, CATEGORY_TRANSIENT_NETWORK)
                    and transient_retries_this_step < max_transient
                ):
                    transient_retries_this_step += 1
                    wait_sec = min(300.0, nm.transient_backoff_base_sec * (2 ** (transient_retries_this_step - 1)))
                    if deadline_epoch is None or (self._clock() + wait_sec) < deadline_epoch:
                        self._log(
                            f"[step {step.id}] {diag.category}; backing off {wait_sec:.0f}s "
                            f"({transient_retries_this_step}/{max_transient})."
                        )
                        self._sleep(wait_sec)
                        continue
                return False

            if outcome.thread_id and not state.thread_id:
                state.thread_id = outcome.thread_id
            if outcome.rollout_path and not state.rollout_path:
                state.rollout_path = str(outcome.rollout_path)
            if outcome.quota_snapshot is not None:
                state.last_quota = outcome.quota_snapshot.to_dict()

            att = AttemptRecord(
                attempt=len(rec.attempts) + 1,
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

                diag = classify_failure(
                    turn_status=outcome.status,
                    abort_reason=outcome.abort_reason,
                    reply_text=outcome.last_agent_message,
                    quota_snapshot=outcome.quota_snapshot,
                    ui_quota_hint=outcome.ui_quota_hint,
                    pause_at_used_percent=nm.pause_at_used_percent if nm.enabled else None,
                    pause_on_budget_limit=nm.pause_on_budget_limit if nm.enabled else True,
                    now_epoch=self._clock(),
                )

                if diag.category == CATEGORY_APPROVAL_REQUIRED:
                    state.status = "paused_approval"
                    state.pause_reason = diag.reason
                    save_checkpoint(state, checkpoint_path)
                    self._notify(
                        notifier,
                        NotificationEvent(
                            event_type="approval_required",
                            level="warning",
                            title=f"Codex Relay 需要人工确认：{plan.name}",
                            plan_name=plan.name,
                            progress=self._progress_str(plan, state),
                            summary=diag.reason,
                            details={"当前步骤": step.display_title()},
                        ),
                    )
                    return False

                if diag.category == CATEGORY_AMBIGUOUS_SESSION:
                    state.status = "paused_ambiguous"
                    state.pause_reason = diag.reason
                    save_checkpoint(state, checkpoint_path)
                    self._notify(
                        notifier,
                        NotificationEvent(
                            event_type="paused",
                            level="warning",
                            title=f"Codex Relay 多会话归属不明已暂停：{plan.name}",
                            plan_name=plan.name,
                            progress=self._progress_str(plan, state),
                            summary=diag.reason,
                            details={"当前步骤": step.display_title()},
                        ),
                    )
                    return False

                if diag.category == CATEGORY_QUOTA_EXHAUSTED:
                    quota_waits_this_step += 1
                    if quota_waits_this_step > max_quota_waits_per_step:
                        state.status = "paused_quota"
                        state.pause_reason = f"{diag.reason} (exceeded max quota wait cycles per step)"
                        save_checkpoint(state, checkpoint_path)
                        return False
                    waited_ok = self._handle_quota_wait(
                        plan=plan,
                        step=step,
                        state=state,
                        checkpoint_path=checkpoint_path,
                        nm=nm,
                        notifier=notifier,
                        reset_at_epoch=diag.reset_at_epoch,
                        quota_reason=diag.reason,
                        deadline_epoch=deadline_epoch,
                        quota_attempt=quota_waits_this_step,
                    )
                    if waited_ok:
                        continue
                    return False

                if (
                    diag.category in (CATEGORY_TRANSIENT_NETWORK, CATEGORY_SESSION_LOCKED)
                    and transient_retries_this_step < max_transient
                ):
                    transient_retries_this_step += 1
                    wait_sec = min(300.0, nm.transient_backoff_base_sec * (2 ** (transient_retries_this_step - 1)))
                    if deadline_epoch is None or (self._clock() + wait_sec) < deadline_epoch:
                        self._log(
                            f"[step {step.id}] {diag.category}; backing off {wait_sec:.0f}s "
                            f"({transient_retries_this_step}/{max_transient})."
                        )
                        self._sleep(wait_sec)
                        continue

                self._log(f"[step {step.id}] turn did not complete: status={outcome.status} ({diag.category})")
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
                if rework_attempt < total_attempts:
                    current_prompt = (
                        f"Your previous reply for step '{step.id}' missed required confirmation "
                        f"marker(s): {missing_tokens}. Please verify the step outcome and include them."
                    )
                    rework_attempt += 1
                    continue
                return False

            if not step.verify_cmd:
                rec.attempts.append(att)
                save_checkpoint(state, checkpoint_path)
                self._log(f"[step {step.id}] completed cleanly (no verify_cmd).")
                return True

            vres = run_verification(
                step.verify_cmd,
                cwd=work_cwd,
                timeout_sec=step.verify_timeout_sec,
            )
            att.verify_passed = vres.passed
            att.verify_exit_code = vres.exit_code
            att.verify_excerpt = vres.error_excerpt(1000) if not vres.passed else vres.stdout_tail[-300:]

            if vres.passed:
                rec.attempts.append(att)
                save_checkpoint(state, checkpoint_path)
                self._log(f"[step {step.id}] local verification PASSED ({vres.duration_sec:.1f}s).")
                return True

            err_fp = _normalize_error_fingerprint(f"{vres.exit_code}\n{vres.error_excerpt(1500)}")
            diff_fp = _git_worktree_diff_fingerprint(work_cwd)
            att.error_fingerprint = err_fp
            att.diff_fingerprint = diff_fp

            is_repeat_err = last_err_fp is not None and err_fp == last_err_fp
            is_no_net_change = (
                diff_fp is None
                or diff_fp == last_diff_fp
                or diff_fp in seen_diff_fps
            )
            stagnant = rework_attempt >= 2 and is_repeat_err and is_no_net_change
            if stagnant:
                att.error = (
                    f"stagnant_rework: repeated identical verification failure "
                    f"(err_fp={err_fp}, diff_fp={diff_fp or 'non-git'})"
                )
            rec.attempts.append(att)
            save_checkpoint(state, checkpoint_path)

            if stagnant:
                self._log(
                    f"[step {step.id}] stagnant rework detected on attempt {rework_attempt}/{total_attempts}; "
                    f"halting early to avoid wasting quota."
                )
                return False

            last_err_fp = err_fp
            last_diff_fp = diff_fp
            if diff_fp is not None:
                seen_diff_fps.add(diff_fp)

            self._log(
                f"[step {step.id}] verification FAILED (exit={vres.exit_code}); "
                f"attempt {rework_attempt}/{total_attempts}."
            )
            if rework_attempt < total_attempts:
                current_prompt = step.retry_prompt_template.format(
                    step_id=step.id,
                    title=step.display_title(),
                    exit_code=vres.exit_code,
                    verify_cmd=step.verify_cmd,
                    error_excerpt=vres.error_excerpt(2000),
                )
            rework_attempt += 1
        return False


_VOLATILE_TOKEN_RE = re.compile(
    r"(?:\b0x[0-9a-fA-F]+\b|\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b|\b\d+(?:\.\d+)?s\b)"
)


def _normalize_error_fingerprint(text: str) -> str:
    cleaned = _VOLATILE_TOKEN_RE.sub("<v>", text)
    collapsed = " ".join(cleaned.split()).strip()
    return hashlib.sha256(collapsed.encode("utf-8", errors="replace")).hexdigest()[:16]


def _git_worktree_diff_fingerprint(cwd: str | Path | None) -> str | None:
    if not cwd:
        return None
    work_dir = Path(cwd).expanduser()
    if not work_dir.is_dir():
        return None
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(work_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=10.0,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return None
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(work_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=10.0,
        )
        diff = subprocess.run(
            ["git", "diff"],
            cwd=str(work_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=15.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    blob = (status.stdout + "\n---\n" + diff.stdout).encode("utf-8", errors="replace")
    return hashlib.sha256(blob).hexdigest()[:16]
