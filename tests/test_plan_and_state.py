"""Unit tests for plan loading, validation, checkpoint persistence, and reporting."""
from __future__ import annotations

from pathlib import Path
import pytest

from codex_relay.plan import load_plan, parse_plan_dict
from codex_relay.state import (
    AttemptRecord,
    CheckpointState,
    StepRecord,
    load_checkpoint,
    render_markdown_report,
    save_checkpoint,
)


def test_load_yaml_plan_and_defaults(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.yaml"
    plan_file.write_text(
        """
name: demo-project
description: Multi-step demo
cwd: /tmp
default_timeout_sec: 600
steps:
  - id: step-a
    title: Implement feature
    prompt: Add helper function
    verify_cmd: pytest -q
    max_retries: 3
  - id: step-b
    prompt: Update docs
    require_reply_contains:
      - DONE
""",
        encoding="utf-8",
    )
    plan = load_plan(plan_file)
    assert plan.name == "demo-project"
    assert len(plan.steps) == 2
    assert plan.steps[0].timeout_sec == 600.0
    assert plan.steps[0].verify_cwd == "/tmp"
    assert plan.steps[0].max_retries == 3
    assert plan.steps[1].require_reply_contains == ["DONE"]


def test_parse_plan_rejects_duplicate_step_ids() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        parse_plan_dict(
            {
                "name": "bad",
                "steps": [
                    {"id": "dup", "prompt": "one"},
                    {"id": "dup", "prompt": "two"},
                ],
            }
        )


def test_parse_plan_rejects_empty_prompt() -> None:
    with pytest.raises(ValueError, match="prompt"):
        parse_plan_dict({"name": "bad", "steps": [{"id": "s1", "prompt": "   "}]})


def test_checkpoint_roundtrip_and_markdown_report(tmp_path: Path) -> None:
    ckpt = CheckpointState(
        run_id="relay_20261227T120000Z",
        plan_name="demo",
        plan_path="plan.yaml",
        driver_name="mock-desktop",
        thread_id="tid-123",
        status="completed",
        steps={
            "s1": StepRecord(
                step_id="s1",
                title="First step",
                status="passed",
                attempts=[
                    AttemptRecord(
                        attempt=1,
                        prompt_preview="Do task 1",
                        turn_status="completed",
                        turn_id="turn-1",
                        duration_ms=2500,
                        tool_calls_count=3,
                        reply_excerpt="All done.",
                        verify_passed=True,
                        verify_exit_code=0,
                    )
                ],
            )
        },
    )
    path = tmp_path / "state" / "ckpt.json"
    save_checkpoint(ckpt, path)
    loaded = load_checkpoint(path)
    assert loaded.run_id == ckpt.run_id
    assert loaded.steps["s1"].attempts[0].verify_passed is True

    md = render_markdown_report(loaded)
    assert "# codex-relay Run Report: demo" in md
    assert "`s1` (First step)" in md
    assert "PASS" in md
