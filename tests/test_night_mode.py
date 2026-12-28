"""Unit & integration tests for night mode: deadlines, Git branch guard, approval pause, and morning report."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import subprocess

from codex_relay.config import RelayConfig
from codex_relay.drivers.base import UiState
from codex_relay.drivers.cua_desktop import _detect_ui_state
from codex_relay.drivers.mock import MockDesktopDriver
from codex_relay.night_mode import (
    NightModeConfig,
    ensure_safe_night_branch,
    resolve_deadline_epoch,
)
from codex_relay.plan import PlanStep, RelayPlan
from codex_relay.runner import RelayRunner
from codex_relay.watcher import RolloutWatcher


def test_resolve_deadline_overnight_stop_at_and_max_runtime() -> None:
    started = datetime(2026, 12, 28, 23, 30, 0, tzinfo=timezone.utc)
    # 23:30 start with stop_at=08:00 wraps to next morning 08:00 (8.5h away).
    # With max_runtime_hours=8.0, 07:30 is earlier and wins!
    cfg = NightModeConfig(enabled=True, stop_at="08:00", max_runtime_hours=8.0)
    deadline, label = resolve_deadline_epoch(cfg, started_at=started)
    assert deadline == datetime(2026, 12, 29, 7, 30, 0, tzinfo=timezone.utc).timestamp()
    assert label == "max_runtime_hours=8h"

    # With max_runtime_hours=10.0, stop_at=08:00 is earlier and wins!
    cfg2 = NightModeConfig(enabled=True, stop_at="08:00", max_runtime_hours=10.0)
    deadline2, label2 = resolve_deadline_epoch(cfg2, started_at=started)
    assert deadline2 == datetime(2026, 12, 29, 8, 0, 0, tzinfo=timezone.utc).timestamp()
    assert label2 == "stop_at=08:00"


def test_ensure_safe_night_branch_auto_switches_off_main(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Dirty worktree file should be preserved when auto-branching.
    (repo / "wip.txt").write_text("keep me\n", encoding="utf-8")

    fixed_now = datetime(2026, 12, 28, 23, 30, 0, tzinfo=timezone.utc)
    res = ensure_safe_night_branch(repo, now=fixed_now)
    assert res.is_git_repo is True
    assert res.switched is True
    assert res.original_branch == "main"
    assert res.active_branch == "codex-relay/night-20261228-2330"
    assert (repo / "wip.txt").read_text(encoding="utf-8") == "keep me\n"

    # Second call on the new branch should NOT switch again.
    res2 = ensure_safe_night_branch(repo, now=fixed_now)
    assert res2.switched is False
    assert res2.active_branch == "codex-relay/night-20261228-2330"


def test_detect_ui_state_recognizes_approval_prompt_and_quota_banner() -> None:
    # Single "Allow" word without a matching deny button should NOT false-positive.
    normal_elements = [
        {"role": "button", "label": "Allow"},
        {"role": "edit", "label": "Ask anything"},
    ]
    st_normal = _detect_ui_state(normal_elements)
    assert st_normal.approval_pending is False
    assert st_normal.quota_limited is False

    # Paired Approve + Deny buttons trigger approval_pending.
    approval_elements = [
        {"role": "button", "label": "Approve once"},
        {"role": "button", "label": "Decline"},
    ]
    st_app = _detect_ui_state(approval_elements)
    assert st_app.approval_pending is True
    assert "Approve" in st_app.approval_excerpt

    # Quota limit banner triggers quota_limited with hint text.
    quota_elements = [
        {"role": "text", "label": "You've reached your usage limit. Try again at 06:00."},
    ]
    st_q = _detect_ui_state(quota_elements)
    assert st_q.quota_limited is True
    assert "06:00" in st_q.quota_hint_text


def test_runner_pauses_immediately_on_approval_prompt_and_writes_morning_report(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "66666666-7777-8888-9999-aaaaaaaaaaaa"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T01-00-00-{tid}.jsonl"

    # Simulate Codex stalling mid-turn while waiting for user approval in the desktop UI.
    def responder(prompt: str, idx: int) -> tuple[str, str]:
        return "hang", ""  # emits neither task_complete nor turn_aborted

    driver = MockDesktopDriver(
        rollout,
        thread_id=tid,
        cwd=tmp_path,
        responder=responder,
        ui_state_provider=lambda _n: UiState(
            busy=False,
            approval_pending=True,
            approval_excerpt="Approve command: rm -rf dist",
        ),
        delay_sec=0.02,
    )
    cfg = RelayConfig(
        codex_home=codex_home,
        poll_interval_sec=0.02,
        start_ack_timeout_sec=2.0,
        post_complete_settle_sec=0.0,
        state_dir=tmp_path / "state",
    )
    runner = RelayRunner(driver, RolloutWatcher(codex_home), cfg)
    plan = RelayPlan(
        name="night-approval-test",
        cwd=str(tmp_path),
        night_mode=NightModeConfig(
            enabled=True,
            pause_on_approval=True,
            git_branch_guard=False,
            generate_morning_report=True,
            ui_poll_interval_sec=0.05,
        ),
        steps=[
            PlanStep(id="step-1", title="Dangerous cleanup", prompt="Clean dist", timeout_sec=10.0),
            PlanStep(id="step-2", title="Next step", prompt="Should not run"),
        ],
    )

    summary = runner.run_plan(plan)
    assert summary.status == "paused_approval"
    assert summary.passed_steps == 0
    assert len(driver.sent_prompts) == 1
    assert summary.pause_reason and "Approve command" in summary.pause_reason
    assert summary.morning_report_path is not None and summary.morning_report_path.is_file()
    report_md = summary.morning_report_path.read_text(encoding="utf-8")
    assert "等待人工审批已暂停" in report_md


def test_runner_stops_cleanly_when_night_deadline_reached(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T01-00-00-{tid}.jsonl"

    virtual_now = [1800000000.0]

    def responder(prompt: str, idx: int) -> tuple[str, str]:
        # Advance virtual clock by 2 hours after step-1 finishes (past 1.5h deadline).
        virtual_now[0] += 7200.0
        return "completed", "Step 1 done"

    driver = MockDesktopDriver(rollout, thread_id=tid, cwd=tmp_path, responder=responder, delay_sec=0.02)
    cfg = RelayConfig(
        codex_home=codex_home,
        poll_interval_sec=0.02,
        start_ack_timeout_sec=2.0,
        post_complete_settle_sec=0.0,
        state_dir=tmp_path / "state",
    )
    runner = RelayRunner(driver, RolloutWatcher(codex_home), cfg, clock_fn=lambda: virtual_now[0])
    plan = RelayPlan(
        name="deadline-test",
        cwd=str(tmp_path),
        night_mode=NightModeConfig(
            enabled=True,
            max_runtime_hours=1.5,
            git_branch_guard=False,
            generate_morning_report=True,
        ),
        steps=[
            PlanStep(id="s1", prompt="First"),
            PlanStep(id="s2", prompt="Second should not start"),
        ],
    )
    summary = runner.run_plan(plan)
    assert summary.status == "stopped_deadline"
    assert summary.passed_steps == 1
    assert len(driver.sent_prompts) == 1
    assert summary.morning_report_path is not None and summary.morning_report_path.is_file()
