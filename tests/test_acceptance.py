"""Unit tests for user-perspective acceptance rubric, fresh ephemeral judge briefs, and 6-layer guardrails."""
from __future__ import annotations

from pathlib import Path
import sys

from codex_relay.audit import collect_audit_bundle, save_audit_bundle
from codex_relay.iteration import (
    create_iteration,
    load_iteration,
    prepare_judge_brief_for_session,
    record_round_review,
)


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
