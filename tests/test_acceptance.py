"""Unit tests for user-perspective acceptance rubric, fresh ephemeral judge briefs, and 6-layer guardrails."""
from __future__ import annotations

from pathlib import Path
import sys
import urllib.parse

from codex_relay.audit import collect_audit_bundle, save_audit_bundle
from codex_relay.config import RelayConfig
from codex_relay.iteration import (
    create_iteration,
    load_iteration,
    prepare_judge_brief_for_session,
    record_round_review,
)
from codex_relay.mcp_server import RelayMcpServer
from codex_relay.notifier import NotificationConfig, Notifier


def test_fresh_judge_brief_generation_with_visual_artifacts_and_prior_failures(tmp_path: Path) -> None:
    shot = tmp_path / "home_1280x720.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")

    _, session_path, _ = create_iteration(
        goal="Polish dashboard UI and smooth scrolling",
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        acceptance_criteria=[
            {
                "id": "ui-01",
                "category": "ui",
                "description": "No text overflow or clipping at 1280x720; buttons wrap cleanly.",
                "verification_hint": "Inspect attached desktop screenshot.",
                "must_pass": True,
            },
            {
                "id": "ux-01",
                "category": "ux",
                "description": "List scrolls smoothly without jitter.",
                "must_pass": True,
            },
        ],
        require_fresh_judge=True,
        target_score=88.0,
        max_rounds=4,
    )

    bundle = collect_audit_bundle(
        tmp_path,
        checks=[f'"{sys.executable}" -c "print(\'ok\')"'],
        evidence_artifacts=[{"path": str(shot), "kind": "screenshot", "description": "1280x720 homepage"}],
    )
    assert len(bundle.evidence_artifacts) == 1
    assert bundle.evidence_artifacts[0].exists is True
    assert bundle.evidence_artifacts[0].size_bytes > 0
    audit_json, audit_md = save_audit_bundle(bundle, tmp_path / "audits", prefix="round_01")
    assert "home_1280x720.png" in audit_md.read_text(encoding="utf-8")

    b1 = prepare_judge_brief_for_session(
        session_path,
        audit_json_path=audit_json,
        audit_md_path=audit_md,
    )
    assert b1["round_num"] == 1
    assert b1["require_fresh_judge"] is True
    assert b1["prior_failed_count"] == 0
    assert Path(b1["brief_path"]).is_file()
    assert "Phase A — Blind Problem Discovery" in b1["judge_brief"]
    assert "ui-01" in b1["judge_brief"]
    assert "home_1280x720.png" in b1["judge_brief"]
    assert "Phase C — Prior Round Unresolved Items" not in b1["judge_brief"]

    # Round 1 judge finds ui-01 overflow failure
    r1 = record_round_review(
        session_path,
        score=72.0,
        verdict="replan",
        summary="Button text overflows on 1280x720.",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-round-1",
        blind_issues=[
            {"severity": "major", "area": "ui", "description": "Submit button clips right edge", "location": "Card.tsx:42"}
        ],
        criterion_judgments=[
            {"criterion_id": "ui-01", "status": "fail", "evidence": "home_1280x720.png", "issue": "Text clips"},
            {"criterion_id": "ux-01", "status": "pass", "evidence": "Smooth scroll"},
        ],
        audit_json_path=str(audit_json),
        audit_md_path=str(audit_md),
    )
    assert r1["should_continue"] is True
    assert r1["failed_must_pass_criteria"] == ["ui-01(fail)"]

    # Round 2 brief must include Phase C with only ui-01 failure (preventing oscillation)
    b2 = prepare_judge_brief_for_session(
        session_path,
        audit_json_path=audit_json,
        audit_md_path=audit_md,
    )
    assert b2["round_num"] == 2
    assert b2["prior_failed_count"] >= 1
    assert b2["previous_judge_session_ids"] == ["judge-round-1"]
    assert "Phase C — Prior Round Unresolved Items" in b2["judge_brief"]
    assert "ui-01" in b2["judge_brief"]


def test_six_guardrails_veto_must_pass_critical_blind_and_reused_judge(tmp_path: Path) -> None:
    _, session_path, _ = create_iteration(
        goal="Zero-defect UI release",
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        acceptance_criteria=[
            {"id": "ui-01", "category": "ui", "description": "No overflow", "must_pass": True},
        ],
        require_fresh_judge=True,
        target_score=85.0,
        max_rounds=6,
        stagnation_limit=0,
    )

    # 1. Orchestrator self-grading cannot accept when require_fresh_judge=True
    d1 = record_round_review(
        session_path,
        score=95.0,
        verdict="accept",
        judge_mode="orchestrator",
        criterion_judgments=[{"criterion_id": "ui-01", "status": "pass"}],
        required_checks_passed=True,
    )
    assert d1["effective_verdict"] == "replan"
    assert "fresh_judge_required" in (d1["guardrail_override"] or "")

    # 2. Fresh judge reports a critical blind issue -> veto accept even at score 92
    d2 = record_round_review(
        session_path,
        score=92.0,
        verdict="accept",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-uuid-1",
        blind_issues=[{"severity": "critical", "area": "ux", "description": "App freezes on fast scroll"}],
        criterion_judgments=[{"criterion_id": "ui-01", "status": "pass"}],
        required_checks_passed=True,
    )
    assert d2["effective_verdict"] == "replan"
    assert "critical_blind_issues" in (d2["guardrail_override"] or "")

    # 3. Fresh judge fails a must_pass criterion -> veto accept
    d3 = record_round_review(
        session_path,
        score=90.0,
        verdict="accept",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-uuid-2",
        criterion_judgments=[{"criterion_id": "ui-01", "status": "fail", "issue": "Still clips"}],
        required_checks_passed=True,
    )
    assert d3["effective_verdict"] == "replan"
    assert "must_pass_criteria_failed" in (d3["guardrail_override"] or "")

    # 4. Reusing an old judge_session_id ("judge-uuid-1") -> veto accept!
    d4 = record_round_review(
        session_path,
        score=93.0,
        verdict="accept",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-uuid-1",
        criterion_judgments=[{"criterion_id": "ui-01", "status": "pass"}],
        required_checks_passed=True,
    )
    assert d4["effective_verdict"] == "replan"
    assert "reused_judge_session_id" in (d4["guardrail_override"] or "")

    # 5. Brand-new ephemeral judge ("judge-uuid-3"), all must_pass green, 0 critical -> ACCEPT!
    d5 = record_round_review(
        session_path,
        score=94.0,
        verdict="accept",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-uuid-3",
        criterion_judgments=[{"criterion_id": "ui-01", "status": "pass", "evidence": "Clean layout"}],
        required_checks_passed=True,
    )
    assert d5["effective_verdict"] == "accept"
    assert d5["should_continue"] is False
    assert d5["status"] == "accepted"

    session = load_iteration(session_path)
    assert session.status == "accepted"
    report_text = Path(d5["report_path"]).read_text(encoding="utf-8")
    assert "judge-uuid-3" in report_text
    assert "App freezes on fast scroll" in report_text


def test_guardrails_reject_missing_must_pass_judgments_and_missing_evidence_artifacts(tmp_path: Path) -> None:
    """Omitting must_pass criterion judgments or having missing evidence files must veto accept."""
    _, session_path, _ = create_iteration(
        goal="Strict evidence completeness check",
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        acceptance_criteria=[
            {"id": "ui-01", "category": "ui", "description": "No overflow", "must_pass": True},
            {"id": "ux-01", "category": "ux", "description": "Smooth scroll", "must_pass": True},
        ],
        require_fresh_judge=True,
        target_score=85.0,
        max_rounds=5,
        stagnation_limit=0,
    )

    # 1. Missing all criterion_judgments -> must veto accept even with score 99!
    d1 = record_round_review(
        session_path,
        score=99.0,
        verdict="accept",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-missing-all",
        criterion_judgments=[],
        required_checks_passed=True,
    )
    assert d1["effective_verdict"] == "replan"
    assert "must_pass_criteria_missing" in (d1["guardrail_override"] or "")
    assert d1["missing_must_pass_criteria"] == ["ui-01", "ux-01"]

    # 2. Only judged ui-01, omitted ux-01 -> still veto!
    d2 = record_round_review(
        session_path,
        score=95.0,
        verdict="accept",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-missing-one",
        criterion_judgments=[{"criterion_id": "ui-01", "status": "pass", "evidence": "ok"}],
        required_checks_passed=True,
    )
    assert d2["effective_verdict"] == "replan"
    assert d2["missing_must_pass_criteria"] == ["ux-01"]
    assert "must_pass_criteria_missing" in (d2["guardrail_override"] or "")

    # 3. Attached evidence artifact does not exist on disk -> veto accept!
    missing_shot = tmp_path / "does_not_exist.png"
    bundle = collect_audit_bundle(
        tmp_path,
        checks=[f'"{sys.executable}" -c "print(\'ok\')"'],
        evidence_artifacts=[{"path": str(missing_shot), "kind": "screenshot"}],
    )
    assert bundle.missing_evidence_artifacts == [str(missing_shot)]
    audit_json, audit_md = save_audit_bundle(bundle, tmp_path / "audits", prefix="missing_art")

    d3 = record_round_review(
        session_path,
        score=96.0,
        verdict="accept",
        judge_mode="fresh_ephemeral",
        judge_session_id="judge-missing-art",
        criterion_judgments=[
            {"criterion_id": "ui-01", "status": "pass", "evidence": "ok"},
            {"criterion_id": "ux-01", "status": "pass", "evidence": "ok"},
        ],
        audit_json_path=str(audit_json),
        audit_md_path=str(audit_md),
    )
    assert d3["effective_verdict"] == "replan"
    assert "missing_evidence_artifacts" in (d3["guardrail_override"] or "")


def test_autopilot_enforces_min_rounds_milestones_major_blind_and_notifies_each_round(tmp_path: Path) -> None:
    """Autopilot mode prevents premature accept, forces deep discovery, and emits per-round phone reports."""
    sent_messages: list[dict[str, str]] = []

    def fake_post(url: str, body: bytes, headers: dict, timeout: float) -> tuple[int, str]:
        parsed = urllib.parse.parse_qs(body.decode("utf-8"))
        sent_messages.append({"title": parsed["title"][0], "desp": parsed["desp"][0]})
        return 200, '{"code":0}'

    notifier = Notifier(
        NotificationConfig(serverchan_key="SCT_TEST_KEY"),
        http_post=fake_post,
    )

    _, session_path, _ = create_iteration(
        goal="Build complete store checkout",
        desired_outcome="Production-ready checkout with full edge-case tests and zero UI clipping.",
        milestones=["Core checkout API", "Edge cases & UI polish"],
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        acceptance_criteria=[
            {"id": "func-01", "category": "functionality", "description": "Checkout succeeds", "must_pass": True},
        ],
        require_fresh_judge=True,
        autonomous_mode=True,
        min_rounds=2,
        target_score=90.0,
        max_rounds=6,
        stagnation_limit=0,
        reject_major_blind_issues=True,
        notify_each_round=True,
    )

    brief1 = prepare_judge_brief_for_session(session_path)
    assert "Desired Final Outcome" in brief1["judge_brief"]
    assert "Continuous Deep-Discovery Mandate" in brief1["judge_brief"]
    assert "Core checkout API" in brief1["judge_brief"]
    assert brief1["remaining_milestones"] == ["Core checkout API", "Edge cases & UI polish"]

    # Round 1: High score 92 & accept requested, but min_rounds=2 and 1 milestone still remaining -> must continue!
    r1 = record_round_review(
        session_path,
        score=92.0,
        verdict="accept",
        summary="Core API done, edge cases remain.",
        judge_mode="fresh_ephemeral",
        judge_session_id="auto-judge-1",
        criterion_judgments=[{"criterion_id": "func-01", "status": "pass", "evidence": "API works"}],
        completed_milestones=["Core checkout API"],
        required_checks_passed=True,
        notifier=notifier,
    )
    assert r1["effective_verdict"] == "replan"
    assert r1["should_continue"] is True
    assert r1["auto_proceed_without_user_confirmation"] is True
    assert "AUTOPILOT ACTIVE" in r1["next_round_directive"]
    assert "min_rounds_not_reached" in (r1["guardrail_override"] or "")
    assert "milestones_incomplete" in (r1["guardrail_override"] or "")
    assert r1["remaining_milestones"] == ["Edge cases & UI polish"]
    assert r1["notification_sent"] is True
    assert "第 1 轮完成" in sent_messages[0]["title"]

    # Round 2: All milestones done, min_rounds met, but major blind issue exists -> blocked by reject_major_blind_issues!
    r2 = record_round_review(
        session_path,
        score=93.0,
        verdict="accept",
        summary="Polish done except one major issue.",
        judge_mode="fresh_ephemeral",
        judge_session_id="auto-judge-2",
        blind_issues=[{"severity": "major", "area": "ui", "description": "Mobile button overlaps footer"}],
        criterion_judgments=[{"criterion_id": "func-01", "status": "pass", "evidence": "ok"}],
        completed_milestones=["Edge cases & UI polish"],
        required_checks_passed=True,
        notifier=notifier,
    )
    assert r2["effective_verdict"] == "replan"
    assert "major_blind_issues" in (r2["guardrail_override"] or "")
    assert r2["auto_proceed_without_user_confirmation"] is True

    # Round 3: Clean pass -> accepted and final notification emitted!
    r3 = record_round_review(
        session_path,
        score=96.0,
        verdict="accept",
        summary="All milestones & polish criteria cleanly verified.",
        judge_mode="fresh_ephemeral",
        judge_session_id="auto-judge-3",
        criterion_judgments=[{"criterion_id": "func-01", "status": "pass", "evidence": "All green"}],
        required_checks_passed=True,
        notifier=notifier,
    )
    assert r3["effective_verdict"] == "accept"
    assert r3["status"] == "accepted"
    assert r3["auto_proceed_without_user_confirmation"] is False
    assert r3["remaining_milestones"] == []
    assert len(sent_messages) == 3
    assert "终验收通过" in sent_messages[2]["title"]


def test_autopilot_stops_gracefully_when_overnight_deadline_reached(tmp_path: Path) -> None:
    virtual_now = [1800000000.0]

    _, session_path, _ = create_iteration(
        goal="Overnight refactor",
        cwd=tmp_path,
        state_dir=tmp_path / "state",
        autonomous_mode=True,
        min_rounds=3,
        max_rounds=10,
        max_runtime_hours=2.0,
        notify_each_round=False,
        clock_fn=lambda: virtual_now[0],
    )
    # Advance clock past the 2-hour deadline before recording Round 1 review.
    virtual_now[0] += 9000.0
    r1 = record_round_review(
        session_path,
        score=78.0,
        verdict="replan",
        summary="Good progress, more work left.",
        required_checks_passed=True,
        clock_fn=lambda: virtual_now[0],
    )
    assert r1["status"] == "stopped_deadline"
    assert r1["should_continue"] is False
    assert r1["recommended_action"] == "deliver_morning_report"
    assert "night_deadline_reached" in (r1["guardrail_override"] or "")


def test_mcp_autopilot_iteration_init_and_record_review(tmp_path: Path) -> None:
    server = RelayMcpServer(RelayConfig(codex_home=tmp_path / ".codex", state_dir=tmp_path / "state"))
    init_res = server.call_tool(
        "relay_iteration_init",
        {
            "goal": "Polish full app overnight",
            "desired_outcome": "Zero bugs, crisp UI, full test coverage",
            "milestones": ["M1: Core", "M2: Polish"],
            "cwd": str(tmp_path),
            "acceptance_criteria": ["All tests green"],
            "autonomous_mode": True,
            "min_rounds": 2,
            "max_rounds": 10,
            "stop_at": "08:00",
            "notify_each_round": False,
        },
    )
    assert init_res["autonomous_mode"] is True
    assert init_res["min_rounds"] == 2
    assert init_res["milestones"] == ["M1: Core", "M2: Polish"]
    assert init_res["deadline_label"] == "stop_at=08:00"

    rev = server.call_tool(
        "relay_record_review",
        {
            "session_path": init_res["session_path"],
            "score": 82,
            "verdict": "replan",
            "judge_mode": "fresh_ephemeral",
            "judge_session_id": "mcp-auto-1",
            "completed_milestones": ["M1: Core"],
            "gaps": ["Finish M2 polish"],
            "required_checks_passed": True,
        },
    )
    assert rev["auto_proceed_without_user_confirmation"] is True
    assert rev["remaining_milestones"] == ["M2: Polish"]
