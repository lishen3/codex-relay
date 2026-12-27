"""Multi-round autonomous review & re-plan iteration state machine."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any

from codex_relay.audit import AuditCheckSpec, collect_audit_bundle, save_audit_bundle
from codex_relay.plan import load_plan
from codex_relay.runner import RelayRunner
from codex_relay.state import utc_now_iso


VALID_VERDICTS = ("accept", "replan", "escalate")


@dataclass
class ReviewDecision:
    """Structured quality/completion assessment produced by an orchestrator reviewer."""

    score: float  # 0..100
    verdict: str  # "accept" | "replan" | "escalate"
    summary: str = ""
    met_criteria: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    next_plan_rationale: str = ""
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
    """Persistent multi-round goal session with anti-loop and stagnation guardrails."""

    iteration_id: str
    goal: str
    cwd: str
    acceptance_criteria: list[str] = field(default_factory=list)
    target_score: float = 85.0
    max_rounds: int = 4
    min_score_delta: float = 3.0
    stagnation_limit: int = 2
    thread_id: str | None = None
    status: str = "active"  # "active" | "accepted" | "escalated"
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    rounds: list[RoundRecord] = field(default_factory=list)
    stop_reason: str | None = None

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
        return cls(
            iteration_id=str(data["iteration_id"]),
            goal=str(data["goal"]),
            cwd=str(data["cwd"]),
            acceptance_criteria=[str(x) for x in (data.get("acceptance_criteria") or [])],
            target_score=float(data.get("target_score", 85.0)),
            max_rounds=int(data.get("max_rounds", 4)),
            min_score_delta=float(data.get("min_score_delta", 3.0)),
            stagnation_limit=int(data.get("stagnation_limit", 2)),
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
    acceptance_criteria: list[str] | None = None,
    target_score: float = 85.0,
    max_rounds: int = 4,
    min_score_delta: float = 3.0,
    stagnation_limit: int = 2,
    thread_id: str | None = None,
) -> tuple[IterationSession, Path, Path]:
    """Create and persist a new multi-round iterative goal session."""
    clean_goal = goal.strip()
    if not clean_goal:
        raise ValueError("Iteration 'goal' must be non-empty.")
    if not (0.0 <= target_score <= 100.0):
        raise ValueError("Iteration 'target_score' must be between 0 and 100.")
    if max_rounds < 1:
        raise ValueError("Iteration 'max_rounds' must be >= 1.")
    if stagnation_limit < 0:
        raise ValueError("Iteration 'stagnation_limit' must be >= 0.")

    work_dir = Path(cwd).expanduser().resolve()
    iter_id = datetime.now(timezone.utc).strftime("iter_%Y%m%dT%H%M%S_%fZ")
    session = IterationSession(
        iteration_id=iter_id,
        goal=clean_goal,
        cwd=str(work_dir),
        acceptance_criteria=[str(c).strip() for c in (acceptance_criteria or []) if str(c).strip()],
        target_score=float(target_score),
        max_rounds=int(max_rounds),
        min_score_delta=float(min_score_delta),
        stagnation_limit=int(stagnation_limit),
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


def record_round_review(
    session_path: Path,
    *,
    score: float,
    verdict: str,
    summary: str = "",
    met_criteria: list[str] | None = None,
    gaps: list[str] | None = None,
    next_plan_rationale: str = "",
    plan_path: str | None = None,
    checkpoint_path: str | None = None,
    audit_json_path: str | None = None,
    audit_md_path: str | None = None,
    required_checks_passed: bool | None = None,
    changed_files_count: int | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Record a reviewer's score/verdict for the completed round and enforce anti-loop guardrails."""
    if not (0.0 <= float(score) <= 100.0):
        raise ValueError("Review 'score' must be between 0 and 100.")
    requested = verdict.strip().lower()
    if requested not in VALID_VERDICTS:
        raise ValueError(f"Invalid verdict '{verdict}'; expected one of {VALID_VERDICTS}.")

    session = load_iteration(session_path)
    if thread_id:
        session.thread_id = thread_id

    # Pull objective facts from audit_json_path if provided and caller omitted explicit flags.
    checks_ok = True if required_checks_passed is None else bool(required_checks_passed)
    changed_count = 0 if changed_files_count is None else int(changed_files_count)
    if audit_json_path:
        ap = Path(audit_json_path).expanduser().resolve()
        if ap.is_file():
            audit_data = json.loads(ap.read_text(encoding="utf-8"))
            if required_checks_passed is None:
                checks_ok = bool(audit_data.get("all_required_checks_passed", True))
            if changed_files_count is None:
                changed_count = len(audit_data.get("changed_files") or [])

    round_num = len(session.rounds) + 1
    effective = requested
    override: str | None = None

    # Guardrail 1 & 2: Refuse premature "accept" if required checks failed or score < target_score.
    if effective == "accept" and not checks_ok:
        effective = "replan"
        override = "required_checks_failed"
    elif effective == "accept" and float(score) < session.target_score:
        effective = "replan"
        override = f"score_below_target ({score:.1f} < {session.target_score:.1f})"

    # Guardrail 3 & 4: Anti-loop checks when continuing ("replan").
    scores_so_far = [r.review.score for r in session.rounds if r.review is not None] + [float(score)]
    if effective == "replan":
        if round_num >= session.max_rounds:
            effective = "escalate"
            override = (
                f"{override}; max_rounds_reached ({round_num}/{session.max_rounds})"
                if override
                else f"max_rounds_reached ({round_num}/{session.max_rounds})"
            )
        elif _is_stagnating(scores_so_far, session.min_score_delta, session.stagnation_limit):
            effective = "escalate"
            stag_note = (
                f"stagnation_detected (last {session.stagnation_limit} deltas < {session.min_score_delta})"
            )
            override = f"{override}; {stag_note}" if override else stag_note

    decision = ReviewDecision(
        score=float(score),
        verdict=effective,
        summary=summary.strip(),
        met_criteria=[str(x).strip() for x in (met_criteria or []) if str(x).strip()],
        gaps=[str(x).strip() for x in (gaps or []) if str(x).strip()],
        next_plan_rationale=next_plan_rationale.strip(),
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
    return {
        "iteration_id": session.iteration_id,
        "round_num": round_num,
        "status": session.status,
        "score": decision.score,
        "target_score": session.target_score,
        "effective_verdict": effective,
        "requested_verdict": requested,
        "guardrail_override": override,
        "should_continue": should_continue,
        "recommended_action": recommended_action,
        "remaining_rounds": max(0, session.max_rounds - round_num),
        "score_history": scores_so_far,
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
        f"- **Working Directory**: `{session.cwd}`",
        f"- **Status**: `{session.status}`",
        f"- **Target Score**: `{session.target_score:.1f}/100` | **Max Rounds**: `{session.max_rounds}`",
        f"- **Stagnation Guard**: `{session.stagnation_limit}` consecutive deltas `< {session.min_score_delta}`",
        f"- **Thread ID**: `{session.thread_id or 'unbound'}`",
    ]
    if session.stop_reason:
        lines.append(f"- **Stop Reason**: {session.stop_reason}")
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
            lines.append(f"- Score: **{rev.score:.1f}/100** (`{rev.verdict}`)")
            if rev.summary:
                lines.append(f"- Review Summary: {rev.summary}")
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
    acceptance_criteria: list[str] | None = None,
    target_score: float = 85.0,
    max_rounds: int = 4,
    min_score_delta: float = 3.0,
    stagnation_limit: int = 2,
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
        acceptance_criteria=acceptance_criteria,
        target_score=target_score,
        max_rounds=max_rounds,
        min_score_delta=min_score_delta,
        stagnation_limit=stagnation_limit,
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
