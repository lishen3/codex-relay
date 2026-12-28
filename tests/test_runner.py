"""End-to-end tests for RelayRunner multi-step orchestration, rework, and resume."""
from __future__ import annotations

from pathlib import Path
import sys

from codex_relay.config import RelayConfig
from codex_relay.drivers.mock import MockDesktopDriver
from codex_relay.plan import PlanStep, RelayPlan
from codex_relay.runner import RelayRunner
from codex_relay.watcher import RolloutWatcher


def _make_config(codex_home: Path, state_dir: Path) -> RelayConfig:
    return RelayConfig(
        codex_home=codex_home,
        poll_interval_sec=0.02,
        start_ack_timeout_sec=2.0,
        post_complete_settle_sec=0.0,
        state_dir=state_dir,
    )


def test_runner_auto_rework_loop_succeeds_on_second_attempt(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    rollout = codex_home / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T12-00-00-{tid}.jsonl"
    flag_file = tmp_path / "fixed.flag"

    def responder(prompt: str, idx: int) -> tuple[str, str]:
        if idx == 2:
            # Second attempt (rework after verification failed) creates the expected artifact.
            flag_file.write_text("ok", encoding="utf-8")
            return "completed", "Fixed the missing flag file."
        return "completed", "Initial attempt done."

    driver = MockDesktopDriver(rollout, thread_id=tid, responder=responder, delay_sec=0.03)
    watcher = RolloutWatcher(codex_home)
    runner = RelayRunner(driver, watcher, _make_config(codex_home, tmp_path / "state"))

    verify_cmd = f'"{sys.executable}" -c "import pathlib,sys; sys.exit(0 if pathlib.Path({flag_file.as_posix()!r}).exists() else 1)"'
    plan = RelayPlan(
        name="rework-test",
        cwd=str(tmp_path),
        steps=[
            PlanStep(id="step-1", title="Create flag", prompt="Create fixed.flag", verify_cmd=verify_cmd, max_retries=2),
            PlanStep(id="step-2", title="Final summary", prompt="Summarize changes"),
        ],
    )

    summary = runner.run_plan(plan)
    assert summary.status == "completed"
    assert summary.passed_steps == 2
    assert summary.failed_steps == 0
    assert summary.thread_id == tid
    assert len(driver.sent_prompts) == 3
    assert "Local verification failed for step 'step-1'" in driver.sent_prompts[1]
    assert summary.report_path.is_file()
    assert summary.checkpoint_path.is_file()


def test_runner_stops_on_failure_and_resumes_from_checkpoint(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    rollout = codex_home / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T12-00-00-{tid}.jsonl"
    ready_file = tmp_path / "ready.flag"

    driver = MockDesktopDriver(rollout, thread_id=tid, delay_sec=0.03)
    watcher = RolloutWatcher(codex_home)
    runner = RelayRunner(driver, watcher, _make_config(codex_home, tmp_path / "state"))

    verify_cmd = f'"{sys.executable}" -c "import pathlib,sys; sys.exit(0 if pathlib.Path({ready_file.as_posix()!r}).exists() else 2)"'
    plan = RelayPlan(
        name="resume-test",
        cwd=str(tmp_path),
        steps=[
            PlanStep(id="s1", prompt="Step 1"),
            PlanStep(id="s2", prompt="Step 2", verify_cmd=verify_cmd, max_retries=0, stop_on_fail=True),
            PlanStep(id="s3", prompt="Step 3"),
        ],
    )

    first = runner.run_plan(plan)
    assert first.status == "failed"
    assert first.passed_steps == 1
    assert first.failed_steps == 1
    assert len(driver.sent_prompts) == 2

    # Fix precondition externally and resume: s1 must be skipped, s2 and s3 should run and pass.
    ready_file.write_text("ready", encoding="utf-8")
    resumed = runner.run_plan(plan, resume_from=first.checkpoint_path)
    assert resumed.status == "completed"
    assert resumed.passed_steps == 3
    assert len(driver.sent_prompts) == 4
    assert driver.sent_prompts[2] == "Step 2"
    assert driver.sent_prompts[3] == "Step 3"


def test_runner_enforces_required_reply_markers(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "cccccccc-dddd-eeee-ffff-000000000000"
    rollout = codex_home / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T12-00-00-{tid}.jsonl"

    def responder(prompt: str, idx: int) -> tuple[str, str]:
        if idx == 1:
            return "completed", "Finished without marker"
        return "completed", "Finished cleanly: VERIFIED_OK"

    driver = MockDesktopDriver(rollout, thread_id=tid, responder=responder, delay_sec=0.02)
    watcher = RolloutWatcher(codex_home)
    runner = RelayRunner(driver, watcher, _make_config(codex_home, tmp_path / "state"))

    plan = RelayPlan(
        name="marker-test",
        steps=[PlanStep(id="s1", prompt="Confirm", require_reply_contains=["VERIFIED_OK"], max_retries=1)],
    )
    summary = runner.run_plan(plan)
    assert summary.status == "completed"
    assert len(driver.sent_prompts) == 2


def test_runner_resume_invalidates_modified_step_and_downstream_steps(tmp_path: Path) -> None:
    """Editing step-01 prompt/verify_cmd while keeping its ID must re-run step-01 and downstream steps."""
    codex_home = tmp_path / ".codex"
    tid = "dddddddd-eeee-ffff-0000-111111111111"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T12-00-00-{tid}.jsonl"

    driver = MockDesktopDriver(rollout, thread_id=tid, cwd=tmp_path, delay_sec=0.02)
    watcher = RolloutWatcher(codex_home)
    runner = RelayRunner(driver, watcher, _make_config(codex_home, tmp_path / "state"))

    plan_v1 = RelayPlan(
        name="fingerprint-resume",
        cwd=str(tmp_path),
        steps=[
            PlanStep(id="step-01", prompt="Fix login flow"),
            PlanStep(id="step-02", prompt="Run final summary"),
        ],
    )
    first = runner.run_plan(plan_v1)
    assert first.status == "completed"
    assert len(driver.sent_prompts) == 2

    # Same IDs, but step-01 changed from login to payment -> both step-01 and dependent step-02 must re-run.
    plan_v2 = RelayPlan(
        name="fingerprint-resume",
        cwd=str(tmp_path),
        steps=[
            PlanStep(id="step-01", prompt="Fix payment checkout flow"),
            PlanStep(id="step-02", prompt="Run final summary"),
        ],
    )
    resumed = runner.run_plan(plan_v2, resume_from=first.checkpoint_path)
    assert resumed.status == "completed"
    assert len(driver.sent_prompts) == 4
    assert driver.sent_prompts[2] == "Fix payment checkout flow"
    assert driver.sent_prompts[3] == "Run final summary"


def test_runner_stops_early_on_stagnant_identical_rework_loop(tmp_path: Path) -> None:
    """Repeated identical verification failures with no code progress should halt retries early."""
    codex_home = tmp_path / ".codex"
    tid = "eeeeeeee-ffff-0000-1111-222222222222"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T12-00-00-{tid}.jsonl"

    driver = MockDesktopDriver(rollout, thread_id=tid, cwd=tmp_path, delay_sec=0.02)
    watcher = RolloutWatcher(codex_home)
    runner = RelayRunner(driver, watcher, _make_config(codex_home, tmp_path / "state"))

    always_same_err = f'"{sys.executable}" -c "import sys; print(\'AssertionError: stuck on line 42\', file=sys.stderr); sys.exit(1)"'
    plan = RelayPlan(
        name="stagnant-rework-test",
        cwd=str(tmp_path),
        steps=[
            PlanStep(
                id="step-1",
                prompt="Fix broken assertion",
                verify_cmd=always_same_err,
                max_retries=3,  # Would normally run 4 attempts without stagnation detection
            )
        ],
    )
    summary = runner.run_plan(plan)
    assert summary.status == "failed"
    assert len(driver.sent_prompts) == 2
    last_att = summary.state.steps["step-1"].attempts[-1]
    assert last_att.error and "stagnant_rework" in last_att.error
