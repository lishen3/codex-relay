"""Multi-round autonomous review & re-plan iteration state machine."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time
from typing import Any, Callable

from codex_relay.acceptance import (
    AcceptanceCriterion,
    BlindIssue,
    CriterionJudgment,
    build_fresh_judge_brief,
    normalize_acceptance_criteria,
    normalize_blind_issues,
    normalize_criterion_judgments,
)
from codex_relay.audit import AuditCheckSpec, collect_audit_bundle, save_audit_bundle
from codex_relay.night_mode import NightModeConfig, resolve_deadline_epoch
from codex_relay.notifier import NotificationConfig, NotificationEvent, Notifier
from codex_relay.plan import load_plan
from codex_relay.runner import RelayRunner
from codex_relay.state import load_checkpoint, utc_now_iso


VALID_VERDICTS = ("accept", "replan", "escalate")
VALID_JUDGE_MODES = ("fresh_ephemeral", "orchestrator", "external_cmd")


@dataclass
class ReviewDecision:
    """Structured quality/completion assessment produced by an acceptance judge or reviewer."""

    score: float  # 0..100
    verdict: str  # "accept" | "replan" | "escalate"
    summary: str = ""
    met_criteria: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    next_plan_rationale: str = ""
    judge_mode: str = "orchestrator"  # "fresh_ephemeral" | "orchestrator" | "external_cmd"
    judge_session_id: str | None = None
    blind_issues: list[BlindIssue] = field(default_factory=list)
    criterion_judgments: list[CriterionJudgment] = field(default_factory=list)
    completed_milestones: list[str] = field(default_factory=list)
    requested_verdict: str | None = None
    guardrail_override: str | None = None
    reviewed_at: str = field(default_factory=utc_now_iso)


@dataclass
class RoundRecord:
    """Complete record of one Plan -> Execute -> Audit -> Review iteration round."""

    round_num: int
    plan_path: str | None = None
    checkpoint_path: str | None = None
    audit_json_path: str | None = None
    audit_md_path: str | None = None
    required_checks_passed: bool = True
    changed_files_count: int = 0
    review: ReviewDecision | None = None
    recorded_at: str = field(default_factory=utc_now_iso)


@dataclass
class IterationSession:
    """Persistent multi-round goal session with acceptance, autopilot, and anti-loop guardrails."""

    iteration_id: str
    goal: str
    cwd: str
    desired_outcome: str = ""
    milestones: list[str] = field(default_factory=list)
    completed_milestones: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    structured_criteria: list[AcceptanceCriterion] = field(default_factory=list)
    require_fresh_judge: bool = False
    autonomous_mode: bool = False
    min_rounds: int = 1
    target_score: float = 85.0
    max_rounds: int = 4
    min_score_delta: float = 3.0
    stagnation_limit: int = 2
    stop_at: str | None = None
    max_runtime_hours: float | None = None
    deadline_epoch: float | None = None
    deadline_label: str | None = None
    reject_major_blind_issues: bool = False
    notify_each_round: bool = True
    thread_id: str | None = None
    status: str = "active"  # "active" | "accepted" | "escalated" | "stopped_deadline"
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    rounds: list[RoundRecord] = field(default_factory=list)
    stop_reason: str | None = None

    def remaining_milestones(self) -> list[str]:
        done = {m.strip() for m in self.completed_milestones if m.strip()}
        return [m for m in self.milestones if m.strip() and m.strip() not in done]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IterationSession":
        rounds: list[RoundRecord] = []
        for raw_r in data.get("rounds") or []:
            raw_rev = raw_r.get("review")
            review = (
                ReviewDecision(
                    score=float(raw_rev["score"]),
                    verdict=str(raw_rev["verdict"]),
                    summary=str(raw_rev.get("summary", "")),
                    met_criteria=[str(x) for x in (raw_rev.get("met_criteria") or [])],
                    gaps=[str(x) for x in (raw_rev.get("gaps") or [])],
                    next_plan_rationale=str(raw_rev.get("next_plan_rationale", "")),
                    judge_mode=str(raw_rev.get("judge_mode", "orchestrator")),
                    judge_session_id=raw_rev.get("judge_session_id"),
                    blind_issues=normalize_blind_issues(raw_rev.get("blind_issues")),
                    criterion_judgments=normalize_criterion_judgments(raw_rev.get("criterion_judgments")),
                    completed_milestones=[str(x) for x in (raw_rev.get("completed_milestones") or [])],
                    requested_verdict=raw_rev.get("requested_verdict"),
                    guardrail_override=raw_rev.get("guardrail_override"),
                    reviewed_at=str(raw_rev.get("reviewed_at") or utc_now_iso()),
                )
                if isinstance(raw_rev, dict)
                else None
            )
            rounds.append(
                RoundRecord(
                    round_num=int(raw_r["round_num"]),
                    plan_path=raw_r.get("plan_path"),
                    checkpoint_path=raw_r.get("checkpoint_path"),
                    audit_json_path=raw_r.get("audit_json_path"),
                    audit_md_path=raw_r.get("audit_md_path"),
                    required_checks_passed=bool(raw_r.get("required_checks_passed", True)),
                    changed_files_count=int(raw_r.get("changed_files_count", 0)),
                    review=review,
                    recorded_at=str(raw_r.get("recorded_at") or utc_now_iso()),
                )
            )
        raw_struct = data.get("structured_criteria")
        raw_plain = [str(x) for x in (data.get("acceptance_criteria") or [])]
        structured = (
            normalize_acceptance_criteria(raw_struct)
            if raw_struct
            else normalize_acceptance_criteria(raw_plain)
        )
        return cls(
            iteration_id=str(data["iteration_id"]),
            goal=str(data["goal"]),
            cwd=str(data["cwd"]),
            desired_outcome=str(data.get("desired_outcome") or ""),
            milestones=[str(x).strip() for x in (data.get("milestones") or []) if str(x).strip()],
            completed_milestones=[
                str(x).strip() for x in (data.get("completed_milestones") or []) if str(x).strip()
            ],
            acceptance_criteria=raw_plain or [c.description for c in structured],
            structured_criteria=structured,
            require_fresh_judge=bool(data.get("require_fresh_judge", False)),
            autonomous_mode=bool(data.get("autonomous_mode", False)),
            min_rounds=max(1, int(data.get("min_rounds", 1))),
            target_score=float(data.get("target_score", 85.0)),
            max_rounds=int(data.get("max_rounds", 4)),
            min_score_delta=float(data.get("min_score_delta", 3.0)),
            stagnation_limit=int(data.get("stagnation_limit", 2)),
            stop_at=data.get("stop_at"),
            max_runtime_hours=float(data["max_runtime_hours"])
            if data.get("max_runtime_hours") is not None
            else None,
            deadline_epoch=float(data["deadline_epoch"]) if data.get("deadline_epoch") is not None else None,
            deadline_label=data.get("deadline_label"),
            reject_major_blind_issues=bool(data.get("reject_major_blind_issues", False)),
            notify_each_round=bool(data.get("notify_each_round", True)),
            thread_id=data.get("thread_id"),
            status=str(data.get("status", "active")),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
            rounds=rounds,
            stop_reason=data.get("stop_reason"),
        )


def _iterations_dir(state_dir: Path) -> Path:
    d = state_dir / "iterations"
    d.mkdir(parents=True, exist_ok=True)
    return d


def create_iteration(
    *,
    goal: str,
    cwd: str | Path,
    state_dir: Path,
    desired_outcome: str = "",
    milestones: list[str] | None = None,
    acceptance_criteria: list[AcceptanceCriterion | dict[str, Any] | str] | None = None,
    require_fresh_judge: bool = False,
    autonomous_mode: bool = False,
    min_rounds: int = 1,
    target_score: float = 85.0,
    max_rounds: int = 4,
    min_score_delta: float = 3.0,
    stagnation_limit: int = 2,
    stop_at: str | None = None,
    max_runtime_hours: float | None = None,
    reject_major_blind_issues: bool = False,
    notify_each_round: bool = True,
    thread_id: str | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> tuple[IterationSession, Path, Path]:
    """Create and persist a new multi-round iterative goal session."""
    clean_goal = goal.strip()
    if not clean_goal:
        raise ValueError("Iteration 'goal' must be non-empty.")
    if not (0.0 <= target_score <= 100.0):
        raise ValueError("Iteration 'target_score' must be between 0 and 100.")
    if max_rounds < 1:
        raise ValueError("Iteration 'max_rounds' must be >= 1.")
    if min_rounds < 1:
        raise ValueError("Iteration 'min_rounds' must be >= 1.")
    if min_rounds > max_rounds:
        raise ValueError("Iteration 'min_rounds' must be <= 'max_rounds'.")
    if stagnation_limit < 0:
        raise ValueError("Iteration 'stagnation_limit' must be >= 0.")

    deadline_epoch: float | None = None
    deadline_label: str | None = None
    if stop_at or max_runtime_hours is not None:
        nm_cfg = NightModeConfig.from_dict(
            {
                "enabled": True,
                "stop_at": stop_at,
                "max_runtime_hours": max_runtime_hours,
            }
        )
        now_ts = (clock_fn or time.time)()
        deadline_epoch, deadline_label = resolve_deadline_epoch(
            nm_cfg,
            started_at=datetime.fromtimestamp(now_ts).astimezone(),
        )

    clean_milestones = [str(m).strip() for m in (milestones or []) if str(m).strip()]
    work_dir = Path(cwd).expanduser().resolve()
    structured = normalize_acceptance_criteria(acceptance_criteria)
    iter_id = datetime.now(timezone.utc).strftime("iter_%Y%m%dT%H%M%S_%fZ")
    session = IterationSession(
        iteration_id=iter_id,
        goal=clean_goal,
        cwd=str(work_dir),
        desired_outcome=desired_outcome.strip(),
        milestones=clean_milestones,
        acceptance_criteria=[c.description for c in structured],
        structured_criteria=structured,
        require_fresh_judge=bool(require_fresh_judge),
        autonomous_mode=bool(autonomous_mode),
        min_rounds=int(min_rounds),
        target_score=float(target_score),
        max_rounds=int(max_rounds),
        min_score_delta=float(min_score_delta),
        stagnation_limit=int(stagnation_limit),
        stop_at=stop_at.strip() if isinstance(stop_at, str) and stop_at.strip() else None,
        max_runtime_hours=float(max_runtime_hours) if max_runtime_hours is not None else None,
        deadline_epoch=deadline_epoch,
        deadline_label=deadline_label,
        reject_major_blind_issues=bool(reject_major_blind_issues),
        notify_each_round=bool(notify_each_round),
        thread_id=thread_id,
    )
    session_path = _iterations_dir(state_dir) / f"{iter_id}.json"
    report_path = save_iteration(session, session_path)
    return session, session_path, report_path


def load_iteration(path: Path) -> IterationSession:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return IterationSession.from_dict(raw)


def save_iteration(session: IterationSession, path: Path) -> Path:
    """Atomically save iteration session JSON and refresh its Markdown evolution report."""
    session.updated_at = utc_now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(session.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)

    report_path = path.with_suffix(".report.md")
    tmp_md = report_path.with_suffix(".md.tmp")
    tmp_md.write_text(render_iteration_report(session), encoding="utf-8")
    tmp_md.replace(report_path)
    return report_path


def _is_stagnating(scores: list[float], min_score_delta: float, stagnation_limit: int) -> bool:
    """Return True if the last `stagnation_limit` round transitions each improved < `min_score_delta`."""
    if stagnation_limit <= 0 or len(scores) < stagnation_limit + 1:
        return False
    tail = scores[-(stagnation_limit + 1) :]
    deltas = [tail[i + 1] - tail[i] for i in range(len(tail) - 1)]
    return all(delta < min_score_delta for delta in deltas)


def prepare_judge_brief_for_session(
    session_path: Path,
    *,
    audit_json_path: str | Path | None = None,
    audit_md_path: str | Path | None = None,
    extra_evidence_paths: list[str] | None = None,
    save_brief: bool = True,
) -> dict[str, Any]:
    """Generate a sanitized, zero-bias prompt package for a fresh ephemeral acceptance judge."""
    session = load_iteration(session_path)
    next_round = len(session.rounds) + 1

    # Extract only failed items / gaps from the immediately preceding round to prevent oscillation.
    prior_failed: list[str] = []
    if session.rounds and session.rounds[-1].review is not None:
        prev_rev = session.rounds[-1].review
        for j in prev_rev.criterion_judgments:
            if j.status in ("fail", "blocked"):
                detail = j.issue or j.evidence or "previously failed"
                prior_failed.append(f"[{j.criterion_id}] ({j.status}) {detail}")
        for g in prev_rev.gaps:
            if not any(g in existing for existing in prior_failed):
                prior_failed.append(g)

    brief = build_fresh_judge_brief(
        goal=session.goal,
        cwd=session.cwd,
        round_num=next_round,
        criteria=session.structured_criteria,
        audit_json_path=audit_json_path,
        audit_md_path=audit_md_path,
        prior_failed_items=prior_failed,
        extra_evidence_paths=extra_evidence_paths,
        desired_outcome=session.desired_outcome,
        milestones=session.milestones,
        completed_milestones=session.completed_milestones,
        min_rounds=session.min_rounds,
        autonomous_mode=session.autonomous_mode,
        reject_major_blind_issues=session.reject_major_blind_issues,
    )
    brief_path: Path | None = None
    if save_brief:
        brief_dir = session_path.parent / session.iteration_id / f"round_{next_round:02d}"
        brief_dir.mkdir(parents=True, exist_ok=True)
        brief_path = brief_dir / "judge_brief.md"
        brief_path.write_text(brief, encoding="utf-8")

    used_judge_ids = [
        r.review.judge_session_id
        for r in session.rounds
        if r.review is not None and r.review.judge_session_id
    ]
    return {
        "iteration_id": session.iteration_id,
        "round_num": next_round,
        "require_fresh_judge": session.require_fresh_judge,
        "autonomous_mode": session.autonomous_mode,
        "min_rounds": session.min_rounds,
        "remaining_milestones": session.remaining_milestones(),
        "criteria_count": len(session.structured_criteria),
        "prior_failed_count": len(prior_failed),
        "previous_judge_session_ids": used_judge_ids,
        "brief_path": str(brief_path) if brief_path else None,
        "judge_brief": brief,
    }


def record_round_review(
    session_path: Path,
    *,
    score: float,
    verdict: str,
    summary: str = "",
    met_criteria: list[str] | None = None,
    gaps: list[str] | None = None,
    next_plan_rationale: str = "",
    judge_mode: str = "orchestrator",
    judge_session_id: str | None = None,
    blind_issues: list[BlindIssue | dict[str, Any] | str] | None = None,
    criterion_judgments: list[CriterionJudgment | dict[str, Any]] | None = None,
    completed_milestones: list[str] | None = None,
    plan_path: str | None = None,
    checkpoint_path: str | None = None,
    audit_json_path: str | None = None,
    audit_md_path: str | None = None,
    required_checks_passed: bool | None = None,
    changed_files_count: int | None = None,
    thread_id: str | None = None,
    notifier: Notifier | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Record a judge/reviewer's score & verdict for the completed round and enforce 6 guardrails."""
    if not (0.0 <= float(score) <= 100.0):
        raise ValueError("Review 'score' must be between 0 and 100.")
    requested = verdict.strip().lower()
    if requested not in VALID_VERDICTS:
        raise ValueError(f"Invalid verdict '{verdict}'; expected one of {VALID_VERDICTS}.")
    norm_judge_mode = judge_mode.strip().lower()
    if norm_judge_mode not in VALID_JUDGE_MODES:
        raise ValueError(f"Invalid judge_mode '{judge_mode}'; expected one of {VALID_JUDGE_MODES}.")

    session = load_iteration(session_path)
    if thread_id:
        session.thread_id = thread_id

    # Pull objective facts from audit_json_path & checkpoint_path if provided.
    checks_ok = True if required_checks_passed is None else bool(required_checks_passed)
    changed_count = 0 if changed_files_count is None else int(changed_files_count)
    checkpoint_ok: bool | None = None
    missing_artifacts: list[str] = []
    audit_evidence_missing = False

    if audit_json_path:
        ap = Path(audit_json_path).expanduser().resolve()
        if not ap.is_file():
            audit_evidence_missing = True
            checks_ok = False
        else:
            try:
                audit_data = json.loads(ap.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                audit_evidence_missing = True
                checks_ok = False
            else:
                if required_checks_passed is None:
                    checks_ok = bool(audit_data.get("all_required_checks_passed", True))
                if changed_files_count is None:
                    changed_count = len(audit_data.get("changed_files") or [])
                cp_passed_val = audit_data.get("checkpoint_passed")
                cp_summary = audit_data.get("checkpoint_summary")
                if cp_passed_val is not None:
                    checkpoint_ok = bool(cp_passed_val)
                elif isinstance(cp_summary, dict):
                    checkpoint_ok = (
                        str(cp_summary.get("status", "")) == "completed"
                        and int(cp_summary.get("failed_steps", 0)) == 0
                    )
                for art in audit_data.get("evidence_artifacts") or []:
                    if isinstance(art, dict) and not bool(art.get("exists", True)):
                        art_path = str(art.get("path") or "<unknown>")
                        if art_path not in missing_artifacts:
                            missing_artifacts.append(art_path)
                for m_art in audit_data.get("missing_evidence_artifacts") or []:
                    m_str = str(m_art)
                    if m_str and m_str not in missing_artifacts:
                        missing_artifacts.append(m_str)

    if checkpoint_path and checkpoint_ok is not False:
        cp = Path(checkpoint_path).expanduser().resolve()
        if not cp.is_file():
            checkpoint_ok = False
        else:
            try:
                cp_state = load_checkpoint(cp)
                checkpoint_ok = cp_state.status == "completed" and all(
                    rec.status == "passed" for rec in cp_state.steps.values()
                )
            except (OSError, ValueError, KeyError):
                checkpoint_ok = False

    norm_blind = normalize_blind_issues(blind_issues)
    norm_judgments = normalize_criterion_judgments(criterion_judgments)

    # Check prior judge IDs to enforce ephemeral one-shot judge uniqueness.
    prior_judge_ids = {
        r.review.judge_session_id
        for r in session.rounds
        if r.review is not None and r.review.judge_session_id
    }
    clean_judge_id = judge_session_id.strip() if isinstance(judge_session_id, str) and judge_session_id.strip() else None

    # Compute veto conditions from structured criteria and blind issues.
    must_pass_list = [c.id for c in session.structured_criteria if c.must_pass]
    must_pass_ids = set(must_pass_list)
    failed_must_pass: list[str] = []
    failed_must_pass_ids: set[str] = set()
    passed_must_pass_ids: set[str] = set()
    for j in norm_judgments:
        if j.status in ("fail", "blocked") and (not must_pass_ids or j.criterion_id in must_pass_ids):
            failed_must_pass.append(f"{j.criterion_id}({j.status})")
            failed_must_pass_ids.add(j.criterion_id)
        elif j.status == "pass" and j.criterion_id in must_pass_ids:
            passed_must_pass_ids.add(j.criterion_id)

    missing_must_pass = [
        cid for cid in must_pass_list if cid not in passed_must_pass_ids and cid not in failed_must_pass_ids
    ]
    critical_blind = [b.description for b in norm_blind if b.severity == "critical"]
    major_blind = [b.description for b in norm_blind if b.severity == "major"]

    # Merge newly verified milestones into session milestone progress.
    newly_done_milestones = [str(m).strip() for m in (completed_milestones or []) if str(m).strip()]
    for m in newly_done_milestones:
        if m not in session.completed_milestones:
            session.completed_milestones.append(m)
    remaining_milestones = session.remaining_milestones()

    round_num = len(session.rounds) + 1
    effective = requested
    override_reasons: list[str] = []

    if effective == "accept":
        # Guardrail 1: Required local checks, checkpoint execution, and audit evidence must be valid.
        if audit_evidence_missing:
            override_reasons.append("audit_evidence_missing")
        if not checks_ok:
            override_reasons.append("required_checks_failed")
        if checkpoint_ok is False:
            override_reasons.append("checkpoint_execution_failed")
        if missing_artifacts:
            override_reasons.append(f"missing_evidence_artifacts ({len(missing_artifacts)})")
        # Guardrail 2: Score must meet target_score.
        if float(score) < session.target_score:
            override_reasons.append(f"score_below_target ({score:.1f} < {session.target_score:.1f})")
        # Guardrail 5: Every must_pass criterion must be explicitly judged PASS, and 0 critical blind issues.
        if failed_must_pass:
            override_reasons.append(f"must_pass_criteria_failed ({', '.join(failed_must_pass)})")
        if missing_must_pass:
            override_reasons.append(f"must_pass_criteria_missing ({', '.join(missing_must_pass)})")
        if critical_blind:
            override_reasons.append(f"critical_blind_issues ({len(critical_blind)})")
        if session.reject_major_blind_issues and major_blind:
            override_reasons.append(f"major_blind_issues ({len(major_blind)})")
        # Guardrail 6: Fresh ephemeral judge requirement & non-reuse check.
        if session.require_fresh_judge:
            if norm_judge_mode != "fresh_ephemeral":
                override_reasons.append(f"fresh_judge_required (got judge_mode={norm_judge_mode})")
            elif not clean_judge_id:
                override_reasons.append("fresh_judge_session_id_missing")
            elif clean_judge_id in prior_judge_ids:
                override_reasons.append(f"reused_judge_session_id ({clean_judge_id})")
        # Guardrail 7: Autopilot long-run depth (min_rounds + milestones completion).
        if round_num < session.min_rounds:
            override_reasons.append(f"min_rounds_not_reached ({round_num}/{session.min_rounds})")
        if remaining_milestones:
            override_reasons.append(f"milestones_incomplete ({len(remaining_milestones)} remaining)")
        if override_reasons:
            effective = "replan"

    # Guardrail 3, 4 & 8: Anti-loop and night deadline checks when continuing ("replan").
    scores_so_far = [r.review.score for r in session.rounds if r.review is not None] + [float(score)]
    now_ts = (clock_fn or time.time)()
    hit_deadline = False
    if effective == "replan":
        if session.deadline_epoch is not None and now_ts >= session.deadline_epoch:
            effective = "escalate"
            hit_deadline = True
            override_reasons.append(f"night_deadline_reached ({session.deadline_label or 'deadline'})")
        elif round_num >= session.max_rounds:
            effective = "escalate"
            override_reasons.append(f"max_rounds_reached ({round_num}/{session.max_rounds})")
        elif _is_stagnating(scores_so_far, session.min_score_delta, session.stagnation_limit):
            effective = "escalate"
            override_reasons.append(
                f"stagnation_detected (last {session.stagnation_limit} deltas < {session.min_score_delta})"
            )

    override = "; ".join(override_reasons) if override_reasons else None

    # Merge explicit gaps with failed/missing judgments, execution failures, remaining milestones, and blind issues.
    merged_gaps = [str(x).strip() for x in (gaps or []) if str(x).strip()]
    if checkpoint_ok is False:
        tag = "[execution] Local relay plan checkpoint did not complete cleanly"
        if tag not in merged_gaps:
            merged_gaps.append(tag)
    for m_art in missing_artifacts:
        tag = f"[evidence] Missing required evidence artifact: {m_art}"
        if tag not in merged_gaps:
            merged_gaps.append(tag)
    for cid in missing_must_pass:
        tag = f"[{cid}] Missing required must_pass criterion judgment"
        if tag not in merged_gaps:
            merged_gaps.append(tag)
    for j in norm_judgments:
        if j.status in ("fail", "blocked"):
            tag = f"[{j.criterion_id}] {j.issue or j.evidence or j.status}".strip()
            if tag not in merged_gaps:
                merged_gaps.append(tag)
    for b in norm_blind:
        if b.severity == "critical" or (session.reject_major_blind_issues and b.severity == "major"):
            tag = f"[blind:{b.severity}:{b.area}] {b.description}"
            if tag not in merged_gaps:
                merged_gaps.append(tag)
    for rem_m in remaining_milestones:
        tag = f"[milestone] {rem_m}"
        if tag not in merged_gaps:
            merged_gaps.append(tag)

    decision = ReviewDecision(
        score=float(score),
        verdict=effective,
        summary=summary.strip(),
        met_criteria=[str(x).strip() for x in (met_criteria or []) if str(x).strip()],
        gaps=merged_gaps,
        next_plan_rationale=next_plan_rationale.strip(),
        judge_mode=norm_judge_mode,
        judge_session_id=clean_judge_id,
        blind_issues=norm_blind,
        criterion_judgments=norm_judgments,
        completed_milestones=newly_done_milestones,
        requested_verdict=requested if requested != effective else None,
        guardrail_override=override,
    )
    record = RoundRecord(
        round_num=round_num,
        plan_path=plan_path,
        checkpoint_path=checkpoint_path,
        audit_json_path=audit_json_path,
        audit_md_path=audit_md_path,
        required_checks_passed=checks_ok,
        changed_files_count=changed_count,
        review=decision,
    )
    session.rounds.append(record)

    if effective == "accept":
        session.status = "accepted"
        session.stop_reason = f"Target quality reached on round {round_num} (score={score:.1f})."
        should_continue = False
        recommended_action = "deliver_final_report"
    elif hit_deadline:
        session.status = "stopped_deadline"
        session.stop_reason = f"Reached overnight deadline ({session.deadline_label}) after round {round_num}."
        should_continue = False
        recommended_action = "deliver_morning_report"
    elif effective == "escalate":
        session.status = "escalated"
        session.stop_reason = override or "Reviewer escalated for human decision."
        should_continue = False
        recommended_action = "escalate_to_user"
    else:
        session.status = "active"
        session.stop_reason = None
        should_continue = True
        recommended_action = "replan_and_run_next_round"

    report_path = save_iteration(session, session_path)

    # Emit automatic mobile/webhook progress report when configured.
    notification_sent = False
    active_notifier = notifier
    if active_notifier is None and session.notify_each_round:
        env_ncfg = NotificationConfig.from_dict(None, use_env=True)
        if env_ncfg.has_any_channel():
            active_notifier = Notifier(env_ncfg)

    if active_notifier is not None and session.notify_each_round:
        score_trail = " -> ".join(f"{s:.0f}" for s in scores_so_far)
        milestone_str = (
            f"{len(session.completed_milestones)}/{len(session.milestones)}"
            if session.milestones
            else "-"
        )
        if should_continue:
            ev = NotificationEvent(
                event_type="round_progress",
                level="info",
                title=f"Codex Relay 第 {round_num} 轮完成，自动进入第 {round_num + 1} 轮",
                plan_name=session.goal[:60],
                progress=f"第 {round_num}/{session.max_rounds} 轮 | 评分 {score_trail}",
                summary=decision.summary or f"剩余 {len(decision.gaps)} 个待改进项，正在自动规划下一轮。",
                details={
                    "里程碑进度": milestone_str,
                    "待解决缺口": len(decision.gaps),
                    "下轮方向": decision.next_plan_rationale[:160] or "-",
                },
            )
            res = active_notifier.notify(ev)
            notification_sent = any(v.get("ok") for v in res.values())
        else:
            lvl = "success" if effective == "accept" else "warning"
            title_map = {
                "accepted": f"Codex Relay 终验收通过（共 {round_num} 轮）",
                "stopped_deadline": f"Codex Relay 到点自动收尾（共 {round_num} 轮）",
                "escalated": f"Codex Relay 触发护栏暂停（第 {round_num} 轮）",
            }
            ev = NotificationEvent(
                event_type="finished",
                level=lvl,
                title=title_map.get(session.status, f"Codex Relay 迭代结束（第 {round_num} 轮）"),
                plan_name=session.goal[:60],
                progress=f"共 {round_num} 轮 | 评分走势 {score_trail}",
                summary=session.stop_reason or decision.summary or session.status,
                details={
                    "里程碑进度": milestone_str,
                    "剩余缺口": len(decision.gaps),
                    "演进报告": str(report_path),
                },
            )
            res = active_notifier.notify(ev)
            notification_sent = any(v.get("ok") for v in res.values())

    auto_proceed = bool(should_continue and session.autonomous_mode)
    next_directive = (
        f"AUTOPILOT ACTIVE: User pre-authorized unattended multi-round execution. "
        f"Do NOT pause or ask for plan confirmation. Immediately formulate Round {round_num + 1} "
        f"targeting open_gaps and remaining_milestones, and dispatch to Codex Desktop via codex-relay."
        if auto_proceed
        else (
            f"Proceed to formulate Round {round_num + 1} targeting open_gaps."
            if should_continue
            else (session.stop_reason or "Iteration stopped.")
        )
    )

    return {
        "iteration_id": session.iteration_id,
        "round_num": round_num,
        "status": session.status,
        "score": decision.score,
        "target_score": session.target_score,
        "effective_verdict": effective,
        "requested_verdict": requested,
        "judge_mode": norm_judge_mode,
        "judge_session_id": clean_judge_id,
        "guardrail_override": override,
        "should_continue": should_continue,
        "autonomous_mode": session.autonomous_mode,
        "auto_proceed_without_user_confirmation": auto_proceed,
        "recommended_action": recommended_action,
        "next_round_directive": next_directive,
        "remaining_rounds": max(0, session.max_rounds - round_num),
        "score_history": scores_so_far,
        "blind_issues_count": len(norm_blind),
        "failed_must_pass_criteria": failed_must_pass,
        "missing_must_pass_criteria": missing_must_pass,
        "completed_milestones": list(session.completed_milestones),
        "remaining_milestones": remaining_milestones,
        "checkpoint_passed": checkpoint_ok,
        "missing_evidence_artifacts": missing_artifacts,
        "notification_sent": notification_sent,
        "open_gaps": decision.gaps,
        "session_path": str(session_path),
        "report_path": str(report_path),
    }


def render_iteration_report(session: IterationSession) -> str:
    """Render multi-round score evolution and gap-closure history as Markdown."""
    lines = [
        f"# Iteration Report: {session.iteration_id}",
        "",
        f"- **Goal**: {session.goal}",
        *(
            [f"- **Desired Final Outcome**: {session.desired_outcome}"]
            if session.desired_outcome
            else []
        ),
        f"- **Working Directory**: `{session.cwd}`",
        f"- **Status**: `{session.status}` | **Autopilot Mode**: `{session.autonomous_mode}`",
        f"- **Target Score**: `{session.target_score:.1f}/100` | **Rounds**: `min={session.min_rounds}, max={session.max_rounds}`",
        f"- **Stagnation Guard**: `{session.stagnation_limit}` consecutive deltas `< {session.min_score_delta}`",
        *(
            [f"- **Overnight Deadline**: `{session.deadline_label}`"]
            if session.deadline_label
            else []
        ),
        f"- **Thread ID**: `{session.thread_id or 'unbound'}`",
    ]
    if session.stop_reason:
        lines.append(f"- **Stop Reason**: {session.stop_reason}")
    lines.append("")

    if session.milestones:
        done_set = {m.strip() for m in session.completed_milestones}
        lines.append("## Milestones")
        lines.append("")
        for m in session.milestones:
            mark = "x" if m.strip() in done_set else " "
            lines.append(f"- [{mark}] {m}")
        lines.append("")

    if session.acceptance_criteria:
        lines.append("## Acceptance Criteria")
        lines.append("")
        for idx, c in enumerate(session.acceptance_criteria, start=1):
            lines.append(f"{idx}. {c}")
        lines.append("")

    lines.extend(
        [
            "## Round Evolution",
            "",
            "| Round | Score | Checks | Changed Files | Verdict | Guardrail Override | Open Gaps |",
            "|---:|---:|:---:|---:|:---:|---|---:|",
        ]
    )
    for r in session.rounds:
        rev = r.review
        score_str = f"{rev.score:.1f}" if rev else "-"
        verdict_str = rev.verdict if rev else "-"
        override_str = rev.guardrail_override or "-" if rev else "-"
        gaps_count = len(rev.gaps) if rev else 0
        lines.append(
            f"| {r.round_num} | {score_str} | {'PASS' if r.required_checks_passed else 'FAIL'} | "
            f"{r.changed_files_count} | `{verdict_str}` | {override_str} | {gaps_count} |"
        )
    lines.append("")

    for r in session.rounds:
        rev = r.review
        lines.append(f"### Round {r.round_num}")
        lines.append("")
        if r.plan_path:
            lines.append(f"- Plan: `{r.plan_path}`")
        if r.checkpoint_path:
            lines.append(f"- Checkpoint: `{r.checkpoint_path}`")
        if r.audit_md_path:
            lines.append(f"- Audit Sheet: `{r.audit_md_path}`")
        if rev:
            judge_tag = f"judge=`{rev.judge_mode}`" + (f" (`{rev.judge_session_id}`)" if rev.judge_session_id else "")
            lines.append(f"- Score: **{rev.score:.1f}/100** (`{rev.verdict}` | {judge_tag})")
            if rev.summary:
                lines.append(f"- Review Summary: {rev.summary}")
            if rev.blind_issues:
                lines.append(f"- Blind Discovery Issues ({len(rev.blind_issues)}):")
                for b in rev.blind_issues:
                    loc = f" @ `{b.location}`" if b.location else ""
                    lines.append(f"  - [{b.severity}/{b.area}] {b.description}{loc}")
            if rev.criterion_judgments:
                lines.append("- User-Perspective Criterion Judgments:")
                for j in rev.criterion_judgments:
                    detail = j.issue or j.evidence
                    lines.append(f"  - `{j.criterion_id}`: **{j.status.upper()}**" + (f" — {detail}" if detail else ""))
            if rev.gaps:
                lines.append("- Identified Gaps:")
                for g in rev.gaps:
                    lines.append(f"  - {g}")
            if rev.next_plan_rationale:
                lines.append(f"- Next Round Rationale: {rev.next_plan_rationale}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_cli_iteration_loop(
    runner: RelayRunner,
    *,
    goal: str,
    initial_plan_path: Path,
    review_cmd: str,
    cwd: Path,
    state_dir: Path,
    audit_checks: list[AuditCheckSpec | dict[str, Any] | str] | None = None,
    desired_outcome: str = "",
    milestones: list[str] | None = None,
    acceptance_criteria: list[AcceptanceCriterion | dict[str, Any] | str] | None = None,
    require_fresh_judge: bool = False,
    autonomous_mode: bool = False,
    min_rounds: int = 1,
    target_score: float = 85.0,
    max_rounds: int = 4,
    min_score_delta: float = 3.0,
    stagnation_limit: int = 2,
    stop_at: str | None = None,
    max_runtime_hours: float | None = None,
    reject_major_blind_issues: bool = False,
    notify_each_round: bool = True,
    thread_id: str | None = None,
    review_timeout_sec: float = 600.0,
) -> dict[str, Any]:
    """Run an automated CLI Execute -> Audit -> External Review -> Re-Plan loop.

    `review_cmd` receives template variables `{audit_json}`, `{audit_md}`, `{session_json}`,
    `{round_num}`, `{review_out}`, and `{next_plan_out}`. It must write a JSON object to
    `{review_out}` containing `score`, `verdict`, `summary`, `gaps`, and (when `verdict == "replan"`)
    write the next YAML/JSON plan to `{next_plan_out}` (or set `next_plan_path` in review JSON).
    """
    session, session_path, report_path = create_iteration(
        goal=goal,
        cwd=cwd,
        state_dir=state_dir,
        desired_outcome=desired_outcome,
        milestones=milestones,
        acceptance_criteria=acceptance_criteria,
        require_fresh_judge=require_fresh_judge,
        autonomous_mode=autonomous_mode,
        min_rounds=min_rounds,
        target_score=target_score,
        max_rounds=max_rounds,
        min_score_delta=min_score_delta,
        stagnation_limit=stagnation_limit,
        stop_at=stop_at,
        max_runtime_hours=max_runtime_hours,
        reject_major_blind_issues=reject_major_blind_issues,
        notify_each_round=notify_each_round,
        thread_id=thread_id,
    )
    iter_work_dir = session_path.parent / session.iteration_id
    iter_work_dir.mkdir(parents=True, exist_ok=True)

    current_plan_path = initial_plan_path.expanduser().resolve()
    active_thread_id = thread_id
    last_decision: dict[str, Any] = {}

    for round_num in range(1, max_rounds + 1):
        plan = load_plan(current_plan_path)
        summary = runner.run_plan(
            plan,
            thread_id=active_thread_id,
            state_dir=iter_work_dir / f"round_{round_num:02d}",
        )
        if summary.thread_id:
            active_thread_id = summary.thread_id

        bundle = collect_audit_bundle(
            cwd,
            checks=audit_checks,
            checkpoint_path=summary.checkpoint_path,
        )
        audit_json, audit_md = save_audit_bundle(
            bundle,
            iter_work_dir / f"round_{round_num:02d}",
            prefix=f"round_{round_num:02d}",
        )

        review_out = iter_work_dir / f"round_{round_num:02d}" / "review.json"
        next_plan_out = iter_work_dir / f"round_{round_num + 1:02d}" / "plan.yaml"
        next_plan_out.parent.mkdir(parents=True, exist_ok=True)

        cmd = review_cmd.format(
            audit_json=str(audit_json),
            audit_md=str(audit_md),
            session_json=str(session_path),
            round_num=round_num,
            review_out=str(review_out),
            next_plan_out=str(next_plan_out),
        )
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=review_timeout_sec,
        )
        if proc.returncode != 0 or not review_out.is_file():
            err_msg = (proc.stderr or proc.stdout or f"review_cmd exited with code {proc.returncode}").strip()[:800]
            last_decision = record_round_review(
                session_path,
                score=0.0,
                verdict="escalate",
                summary=f"External review command failed: {err_msg}",
                gaps=[f"review_cmd failure (exit={proc.returncode})"],
                plan_path=str(current_plan_path),
                checkpoint_path=str(summary.checkpoint_path),
                audit_json_path=str(audit_json),
                audit_md_path=str(audit_md),
                thread_id=active_thread_id,
            )
            break

        rev_data = json.loads(review_out.read_text(encoding="utf-8"))
        last_decision = record_round_review(
            session_path,
            score=float(rev_data.get("score", 0.0)),
            verdict=str(rev_data.get("verdict", "escalate")),
            summary=str(rev_data.get("summary", "")),
            met_criteria=rev_data.get("met_criteria"),
            gaps=rev_data.get("gaps"),
            next_plan_rationale=str(rev_data.get("next_plan_rationale", "")),
            judge_mode=str(rev_data.get("judge_mode") or "external_cmd"),
            judge_session_id=rev_data.get("judge_session_id"),
            blind_issues=rev_data.get("blind_issues"),
            criterion_judgments=rev_data.get("criterion_judgments"),
            completed_milestones=rev_data.get("completed_milestones"),
            plan_path=str(current_plan_path),
            checkpoint_path=str(summary.checkpoint_path),
            audit_json_path=str(audit_json),
            audit_md_path=str(audit_md),
            thread_id=active_thread_id,
        )
        report_path = Path(last_decision["report_path"])

        if not last_decision["should_continue"]:
            break

        explicit_next = rev_data.get("next_plan_path")
        candidate_next = Path(explicit_next).expanduser().resolve() if explicit_next else next_plan_out
        if not candidate_next.is_file():
            last_decision = record_round_review(
                session_path,
                score=float(rev_data.get("score", 0.0)),
                verdict="escalate",
                summary="Reviewer requested replan but did not produce a next plan file.",
                gaps=rev_data.get("gaps") or ["Missing next_plan_out file"],
                plan_path=str(current_plan_path),
                checkpoint_path=str(summary.checkpoint_path),
                audit_json_path=str(audit_json),
                audit_md_path=str(audit_md),
                thread_id=active_thread_id,
            )
            break
        current_plan_path = candidate_next

    final_session = load_iteration(session_path)
    return {
        "iteration_id": final_session.iteration_id,
        "status": final_session.status,
        "rounds_completed": len(final_session.rounds),
        "final_score": final_session.rounds[-1].review.score if final_session.rounds and final_session.rounds[-1].review else None,
        "stop_reason": final_session.stop_reason,
        "session_path": str(session_path),
        "report_path": str(report_path),
        "last_decision": last_decision,
    }
