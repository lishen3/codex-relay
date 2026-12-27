"""Unit tests for multi-round autonomous review & re-plan iteration state machine."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from codex_relay.config import RelayConfig
from codex_relay.drivers.mock import MockDesktopDriver
from codex_relay.iteration import (
    create_iteration,
    load_iteration,
    record_round_review,
    run_cli_iteration_loop,
)
from codex_relay.runner import RelayRunner
from codex_relay.watcher import RolloutWatcher


def test_iteration_replan_then_accept_flow(tmp_path: Path) -> None:
    session, session_path, report_path = create_iteration(
        goal="Build clean CLI utility",
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        acceptance_criteria=["Core logic works", "Edge cases tested"],
        target_score=85.0,
        max_rounds=4,
    )
    assert session.status == "active"
    assert report_path.is_file()

    r1 = record_round_review(
        session_path,
        score=70.0,
        verdict="replan",
        summary="Core path works but edge cases missing.",
        met_criteria=["Core logic works"],
        gaps=["Add empty input edge-case tests"],
        next_plan_rationale="Target edge cases in Round 2",
        required_checks_passed=True,
        changed_files_count=2,
    )
    assert r1["effective_verdict"] == "replan"
    assert r1["should_continue"] is True
    assert r1["recommended_action"] == "replan_and_run_next_round"
    assert r1["remaining_rounds"] == 3

    r2 = record_round_review(
        session_path,
        score=91.0,
        verdict="accept",
        summary="All criteria satisfied cleanly.",
        met_criteria=["Core logic works", "Edge cases tested"],
        gaps=[],
        required_checks_passed=True,
        changed_files_count=3,
    )
    assert r2["effective_verdict"] == "accept"
    assert r2["should_continue"] is False
    assert r2["status"] == "accepted"
    assert r2["score_history"] == [70.0, 91.0]

    loaded = load_iteration(session_path)
    assert loaded.status == "accepted"
    assert len(loaded.rounds) == 2
    report_text = Path(r2["report_path"]).read_text(encoding="utf-8")
    assert "91.0" in report_text and "Round 2" in report_text


def test_guardrail_rejects_premature_accept_on_failed_checks_or_low_score(tmp_path: Path) -> None:
    _, session_path, _ = create_iteration(
        goal="Hardened module",
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        target_score=85.0,
        max_rounds=4,
    )
    # 1. High score but required checks failed -> forced replan
    d1 = record_round_review(
        session_path,
        score=92.0,
        verdict="accept",
        gaps=["pytest failed"],
        required_checks_passed=False,
    )
    assert d1["effective_verdict"] == "replan"
    assert d1["guardrail_override"] == "required_checks_failed"
    assert d1["should_continue"] is True

    # 2. Checks passed but score below target -> forced replan
    d2 = record_round_review(
        session_path,
        score=78.0,
        verdict="accept",
        gaps=["Missing docstrings"],
        required_checks_passed=True,
    )
    assert d2["effective_verdict"] == "replan"
    assert d2["guardrail_override"] and "score_below_target" in d2["guardrail_override"]
    assert d2["should_continue"] is True


def test_guardrail_enforces_stagnation_and_max_rounds(tmp_path: Path) -> None:
    _, s_stag, _ = create_iteration(
        goal="Stagnation test",
        cwd=tmp_path,
        state_dir=tmp_path / "state1",
        target_score=90.0,
        max_rounds=6,
        min_score_delta=3.0,
        stagnation_limit=2,
    )
    record_round_review(s_stag, score=70.0, verdict="replan", required_checks_passed=True)
    r2 = record_round_review(s_stag, score=71.0, verdict="replan", required_checks_passed=True)
    assert r2["should_continue"] is True  # Only 1 stagnant delta so far
    r3 = record_round_review(s_stag, score=72.0, verdict="replan", required_checks_passed=True)
    assert r3["effective_verdict"] == "escalate"
    assert r3["should_continue"] is False
    assert r3["guardrail_override"] and "stagnation_detected" in r3["guardrail_override"]

    _, s_max, _ = create_iteration(
        goal="Max rounds test",
        cwd=tmp_path,
        state_dir=tmp_path / "state2",
        target_score=90.0,
        max_rounds=2,
        stagnation_limit=0,
    )
    record_round_review(s_max, score=60.0, verdict="replan", required_checks_passed=True)
    r_last = record_round_review(s_max, score=75.0, verdict="replan", required_checks_passed=True)
    assert r_last["effective_verdict"] == "escalate"
    assert r_last["should_continue"] is False
    assert r_last["guardrail_override"] and "max_rounds_reached" in r_last["guardrail_override"]


def test_run_cli_iteration_loop_end_to_end_two_rounds(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "99999999-8888-7777-6666-555555555555"
    rollout = codex_home / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T19-00-00-{tid}.jsonl"

    plan1 = tmp_path / "plan_round_1.json"
    plan1.write_text(
        json.dumps({"name": "r1", "cwd": str(tmp_path), "steps": [{"id": "s1", "prompt": "Round 1 work"}]}),
        encoding="utf-8",
    )

    reviewer_script = tmp_path / "fake_reviewer.py"
    reviewer_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "from pathlib import Path",
                "round_num = int(sys.argv[1])",
                "review_out = Path(sys.argv[2])",
                "next_plan_out = Path(sys.argv[3])",
                "cwd = sys.argv[4]",
                "if round_num == 1:",
                "    review_out.write_text(json.dumps({'score': 72, 'verdict': 'replan', 'summary': 'Need polish', 'gaps': ['Polish API']}), encoding='utf-8')",
                "    next_plan_out.write_text(json.dumps({'name': 'r2', 'cwd': cwd, 'steps': [{'id': 's2', 'prompt': 'Polish API'}]}), encoding='utf-8')",
                "else:",
                "    review_out.write_text(json.dumps({'score': 92, 'verdict': 'accept', 'summary': 'Great quality', 'gaps': []}), encoding='utf-8')",
            ]
        ),
        encoding="utf-8",
    )

    cfg = RelayConfig(
        codex_home=codex_home,
        poll_interval_sec=0.02,
        start_ack_timeout_sec=2.0,
        post_complete_settle_sec=0.0,
        state_dir=tmp_path / "state",
    )
    driver = MockDesktopDriver(rollout, thread_id=tid, delay_sec=0.02)
    runner = RelayRunner(driver, RolloutWatcher(codex_home), cfg)

    py = sys.executable
    result = run_cli_iteration_loop(
        runner,
        goal="End-to-end auto-review demo",
        initial_plan_path=plan1,
        review_cmd=f'"{py}" "{reviewer_script}" {{round_num}} "{{review_out}}" "{{next_plan_out}}" "{tmp_path}"',
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        audit_checks=[f'"{py}" -c "print(\'pass\')"'],
        target_score=85.0,
        max_rounds=3,
    )

    assert result["status"] == "accepted"
    assert result["rounds_completed"] == 2
    assert result["final_score"] == 92.0
    assert len(driver.sent_prompts) == 2
    assert Path(result["report_path"]).is_file()
