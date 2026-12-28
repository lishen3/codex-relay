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
        criterion_judgments=[
            {"criterion_id": "ac-01", "status": "pass", "evidence": "Core tests green"},
            {"criterion_id": "ac-02", "status": "pass", "evidence": "Edge cases covered"},
        ],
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


def test_run_cli_iteration_loop_blocks_accept_on_critical_blind_issue_or_failed_plan(tmp_path: Path) -> None:
    """CLI loop must forward blind_issues/criterion_judgments and block accept on critical defects or failed plan."""
    codex_home = tmp_path / ".codex"
    tid = "77777777-8888-7777-6666-555555555555"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T12-00-00-{tid}.jsonl"

    # Case 1: CLI reviewer reports a critical blind issue while still giving verdict='accept' & score=96.
    plan_ok = tmp_path / "plan_ok.json"
    plan_ok.write_text(
        json.dumps({"name": "ok-plan", "cwd": str(tmp_path), "steps": [{"id": "s1", "prompt": "Work"}]}),
        encoding="utf-8",
    )
    reviewer_critical = tmp_path / "reviewer_critical.py"
    reviewer_critical.write_text(
        "\n".join(
            [
                "import json, sys",
                "from pathlib import Path",
                "Path(sys.argv[1]).write_text(json.dumps({",
                "  'score': 96,",
                "  'verdict': 'accept',",
                "  'summary': 'Looks mostly fine',",
                "  'blind_issues': [{'severity': 'critical', 'area': 'logic', 'description': 'Payment double charge'}],",
                "  'criterion_judgments': [{'criterion_id': 'ac-01', 'status': 'pass', 'evidence': 'ok'}],",
                "}), encoding='utf-8')",
            ]
        ),
        encoding="utf-8",
    )

    cfg = RelayConfig(
        codex_home=codex_home,
        poll_interval_sec=0.02,
        start_ack_timeout_sec=2.0,
        post_complete_settle_sec=0.0,
        state_dir=tmp_path / "state_crit",
    )
    runner1 = RelayRunner(MockDesktopDriver(rollout, thread_id=tid, delay_sec=0.02), RolloutWatcher(codex_home), cfg)
    py = sys.executable
    res_crit = run_cli_iteration_loop(
        runner1,
        goal="Block critical blind issue",
        initial_plan_path=plan_ok,
        review_cmd=f'"{py}" "{reviewer_critical}" "{{review_out}}"',
        cwd=tmp_path,
        state_dir=tmp_path / "state_crit",
        acceptance_criteria=["No double charges"],
        target_score=85.0,
        max_rounds=1,
    )
    assert res_crit["status"] == "escalated"
    assert "critical_blind_issues" in (res_crit["last_decision"]["guardrail_override"] or "")

    # Case 2: Local plan step fails, yet external reviewer scores 98 and says accept -> MUST be rejected!
    plan_fail = tmp_path / "plan_fail.json"
    plan_fail.write_text(
        json.dumps(
            {
                "name": "fail-plan",
                "cwd": str(tmp_path),
                "steps": [
                    {
                        "id": "s1",
                        "prompt": "Broken step",
                        "verify_cmd": f'"{py}" -c "import sys; sys.exit(1)"',
                        "max_retries": 0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    reviewer_98 = tmp_path / "reviewer_98.py"
    reviewer_98.write_text(
        "\n".join(
            [
                "import json, sys",
                "from pathlib import Path",
                "Path(sys.argv[1]).write_text(json.dumps({",
                "  'score': 98,",
                "  'verdict': 'accept',",
                "  'summary': 'Rubber stamp 98',",
                "  'criterion_judgments': [{'criterion_id': 'ac-01', 'status': 'pass', 'evidence': 'claimed ok'}],",
                "}), encoding='utf-8')",
            ]
        ),
        encoding="utf-8",
    )
    runner2 = RelayRunner(MockDesktopDriver(rollout, thread_id=tid, delay_sec=0.02), RolloutWatcher(codex_home), cfg)
    res_fail = run_cli_iteration_loop(
        runner2,
        goal="Block failed checkpoint",
        initial_plan_path=plan_fail,
        review_cmd=f'"{py}" "{reviewer_98}" "{{review_out}}"',
        cwd=tmp_path,
        state_dir=tmp_path / "state_fail",
        acceptance_criteria=["Plan succeeds"],
        target_score=85.0,
        max_rounds=1,
    )
    assert res_fail["status"] == "escalated"
    assert "checkpoint_execution_failed" in (res_fail["last_decision"]["guardrail_override"] or "")
