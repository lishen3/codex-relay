"""User-perspective acceptance criteria and zero-bias fresh judge brief generator."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any


VALID_CATEGORIES = ("ui", "ux", "performance", "functionality", "reliability", "docs")
VALID_SEVERITIES = ("critical", "major", "minor")
VALID_JUDGMENT_STATUSES = ("pass", "fail", "blocked")


@dataclass
class AcceptanceCriterion:
    """One concrete, user-observable acceptance criterion."""

    id: str
    description: str
    category: str = "functionality"
    verification_hint: str = ""
    must_pass: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BlindIssue:
    """Issue independently discovered by a fresh judge before checking the rubric."""

    severity: str  # "critical" | "major" | "minor"
    area: str
    description: str
    location: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CriterionJudgment:
    """Per-criterion objective pass/fail verdict produced by a fresh judge."""

    criterion_id: str
    status: str  # "pass" | "fail" | "blocked"
    evidence: str = ""
    issue: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_acceptance_criteria(
    raw_criteria: list[AcceptanceCriterion | dict[str, Any] | str] | None,
) -> list[AcceptanceCriterion]:
    """Normalize plain strings or structured dicts into AcceptanceCriterion objects."""
    items: list[AcceptanceCriterion] = []
    if not raw_criteria:
        return items
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_criteria, start=1):
        if isinstance(raw, AcceptanceCriterion):
            cid = raw.id.strip() or f"ac-{idx:02d}"
            desc = raw.description.strip()
            cat = raw.category.strip().lower() or "functionality"
            hint = raw.verification_hint.strip()
            must_pass = bool(raw.must_pass)
        elif isinstance(raw, str):
            desc = raw.strip()
            if not desc:
                continue
            cid = f"ac-{idx:02d}"
            cat = "functionality"
            hint = ""
            must_pass = True
        elif isinstance(raw, dict):
            desc = str(raw.get("description") or "").strip()
            if not desc:
                raise ValueError(f"Acceptance criterion #{idx} requires a non-empty 'description'.")
            cid = str(raw.get("id") or f"ac-{idx:02d}").strip()
            cat = str(raw.get("category") or "functionality").strip().lower()
            hint = str(raw.get("verification_hint") or "").strip()
            must_pass = bool(raw.get("must_pass", True))
        else:
            raise ValueError(f"Unsupported acceptance criterion type: {type(raw).__name__}")

        if cid in seen_ids:
            raise ValueError(f"Duplicate acceptance criterion id '{cid}'.")
        seen_ids.add(cid)
        if cat not in VALID_CATEGORIES:
            cat = "functionality"
        items.append(
            AcceptanceCriterion(
                id=cid,
                description=desc,
                category=cat,
                verification_hint=hint,
                must_pass=must_pass,
            )
        )
    return items


def normalize_blind_issues(raw_issues: list[BlindIssue | dict[str, Any] | str] | None) -> list[BlindIssue]:
    """Normalize blind-discovery issue items reported by the fresh judge."""
    results: list[BlindIssue] = []
    if not raw_issues:
        return results
    for raw in raw_issues:
        if isinstance(raw, BlindIssue):
            sev = raw.severity.strip().lower()
            if sev not in VALID_SEVERITIES:
                sev = "major"
            results.append(
                BlindIssue(
                    severity=sev,
                    area=raw.area.strip() or "general",
                    description=raw.description.strip(),
                    location=raw.location.strip(),
                )
            )
        elif isinstance(raw, str):
            text = raw.strip()
            if text:
                results.append(BlindIssue(severity="major", area="general", description=text))
        elif isinstance(raw, dict):
            desc = str(raw.get("description") or "").strip()
            if not desc:
                continue
            sev = str(raw.get("severity") or "major").strip().lower()
            if sev not in VALID_SEVERITIES:
                sev = "major"
            results.append(
                BlindIssue(
                    severity=sev,
                    area=str(raw.get("area") or "general").strip(),
                    description=desc,
                    location=str(raw.get("location") or "").strip(),
                )
            )
        else:
            raise ValueError(f"Unsupported blind issue type: {type(raw).__name__}")
    return results


def normalize_criterion_judgments(
    raw_judgments: list[CriterionJudgment | dict[str, Any]] | None,
) -> list[CriterionJudgment]:
    """Normalize per-criterion judge verdicts."""
    results: list[CriterionJudgment] = []
    if not raw_judgments:
        return results
    for idx, raw in enumerate(raw_judgments, start=1):
        if isinstance(raw, CriterionJudgment):
            status = raw.status.strip().lower()
            if status not in VALID_JUDGMENT_STATUSES:
                raise ValueError(f"Invalid judgment status '{raw.status}' for '{raw.criterion_id}'.")
            results.append(
                CriterionJudgment(
                    criterion_id=raw.criterion_id.strip(),
                    status=status,
                    evidence=raw.evidence.strip(),
                    issue=raw.issue.strip(),
                )
            )
        elif isinstance(raw, dict):
            cid = str(raw.get("criterion_id") or "").strip()
            status = str(raw.get("status") or "").strip().lower()
            if not cid:
                raise ValueError(f"Criterion judgment #{idx} requires 'criterion_id'.")
            if status not in VALID_JUDGMENT_STATUSES:
                raise ValueError(
                    f"Invalid judgment status '{status}' for '{cid}'; expected one of {VALID_JUDGMENT_STATUSES}."
                )
            results.append(
                CriterionJudgment(
                    criterion_id=cid,
                    status=status,
                    evidence=str(raw.get("evidence") or "").strip(),
                    issue=str(raw.get("issue") or "").strip(),
                )
            )
        else:
            raise ValueError(f"Unsupported criterion judgment type: {type(raw).__name__}")
    return results


def build_fresh_judge_brief(
    *,
    goal: str,
    cwd: str,
    round_num: int,
    criteria: list[AcceptanceCriterion],
    audit_json_path: str | Path | None = None,
    audit_md_path: str | Path | None = None,
    prior_failed_items: list[str] | None = None,
    extra_evidence_paths: list[str] | None = None,
    desired_outcome: str = "",
    milestones: list[str] | None = None,
    completed_milestones: list[str] | None = None,
    min_rounds: int = 1,
    autonomous_mode: bool = False,
    reject_major_blind_issues: bool = False,
) -> str:
    """Build a sanitized, zero-development-history prompt for a fresh ephemeral judge agent.

    Deliberately excludes developer reasoning, self-reports, and prior coaching logs so the
    independent judge cannot be anchored by the athlete (Codex) or coach (orchestrator).
    """
    audit_summary_lines: list[str] = []
    artifact_lines: list[str] = []

    if audit_json_path:
        ap = Path(audit_json_path).expanduser().resolve()
        if ap.is_file():
            try:
                data = json.loads(ap.read_text(encoding="utf-8"))
                audit_summary_lines.append(
                    f"- Required local checks passed: `{data.get('all_required_checks_passed')}`"
                )
                audit_summary_lines.append(
                    f"- Git diff --check passed: `{data.get('git_diff_check_passed')}`"
                )
                changed = data.get("changed_files") or []
                audit_summary_lines.append(
                    f"- Changed files ({len(changed)}): "
                    + (", ".join(f"`{f}`" for f in changed[:20]) if changed else "none")
                )
                for chk in data.get("checks") or []:
                    audit_summary_lines.append(
                        f"  - check `{chk.get('name')}` (required={chk.get('required')}): "
                        f"`{'PASS' if chk.get('passed') else 'FAIL'}` (exit={chk.get('exit_code')})"
                    )
                for art in data.get("evidence_artifacts") or []:
                    artifact_lines.append(
                        f"- [{art.get('kind', 'artifact')}] `{art.get('path')}`"
                        + (f" — {art.get('description')}" if art.get("description") else "")
                        + ("" if art.get("exists", True) else " *(MISSING)*")
                    )
            except (OSError, ValueError):
                pass

    for path in extra_evidence_paths or []:
        if path and not any(path in line for line in artifact_lines):
            artifact_lines.append(f"- [attachment] `{path}`")

    lines = [
        f"# Independent Acceptance Judge Brief (Round {round_num} — Fresh Ephemeral Verifier)",
        "",
        "You are a **fresh, zero-context, read-only acceptance judge**.",
        "You did NOT write this code and must NOT modify any project files.",
        "Ignore any developer claims of completion; rely strictly on what you directly observe in",
        "the repository, test/audit outputs, and visual/runtime evidence.",
        "",
        "## 1. User Goal",
        "",
        goal.strip(),
        "",
        f"- Target workspace: `{cwd}`",
    ]
    if desired_outcome and desired_outcome.strip():
        lines.extend(["", "### Desired Final Outcome (North Star)", "", desired_outcome.strip(), ""])

    done_set = {m.strip() for m in (completed_milestones or []) if m.strip()}
    remaining_milestones = [m for m in (milestones or []) if m.strip() and m.strip() not in done_set]
    if milestones:
        lines.extend(["", "### Milestone Roadmap Progress", ""])
        for m in milestones:
            mark = "x" if m.strip() in done_set else " "
            lines.append(f"- [{mark}] {m.strip()}")
        lines.append("")

    if audit_md_path:
        lines.append(f"- Objective audit report: `{audit_md_path}`")
    if audit_json_path:
        lines.append(f"- Objective audit JSON: `{audit_json_path}`")

    if audit_summary_lines:
        lines.extend(["", "## 2. Objective Audit Snapshot", "", *audit_summary_lines])

    if artifact_lines:
        lines.extend(["", "## 3. Runtime / Visual Evidence Artifacts to Inspect", "", *artifact_lines])

    lines.extend(["", "## 4. Two-Phase Independent Evaluation Protocol", ""])
    phase_a_extra: list[str] = []
    if autonomous_mode or remaining_milestones or round_num < min_rounds:
        phase_a_extra = [
            "",
            "**Continuous Deep-Discovery Mandate (Unattended Multi-Round Polish)**:",
            f"- Current round is {round_num} (minimum required rounds: {min_rounds}; remaining milestones: {len(remaining_milestones)}).",
            "- Do NOT rubber-stamp `accept` merely because a minimal happy path runs.",
            "- Actively compare the current implementation against the **Desired Final Outcome** and remaining milestones,",
            "  and surface the highest-value real engineering, UX, edge-case, performance, or test gaps to drive the next round.",
        ]
    lines.extend(
        [
            "### Phase A — Blind Problem Discovery (Run BEFORE checking the rubric)",
            "Inspect the changed code, audit evidence, and any UI/runtime artifacts with fresh eyes.",
            "Actively hunt for real defects from an end-user perspective: broken flows, crashes,",
            "frame-rate drops, visual jitter/blur, text overflow or broken wrapping, unresponsive UI,",
            "unhandled edge cases, missing error handling, or regressions.",
            "List every concrete issue under `blind_issues` with severity (`critical`, `major`, `minor`).",
            *phase_a_extra,
            "",
            "### Phase B — User-Perspective Acceptance Rubric",
            "Evaluate EVERY criterion below strictly as `pass`, `fail`, or `blocked`, citing concrete",
            "observed evidence for each item:",
            "",
        ]
    )

    if criteria:
        for c in criteria:
            must_tag = "MUST PASS" if c.must_pass else "recommended"
            hint = f" (How to verify: {c.verification_hint})" if c.verification_hint else ""
            lines.append(f"- **`{c.id}`** [{c.category} | {must_tag}]: {c.description}{hint}")
    else:
        lines.append("- _(No explicit criteria provided; evaluate end-to-end correctness, UX quality, and safety.)_")

    if prior_failed_items:
        lines.extend(
            [
                "",
                "### Phase C — Prior Round Unresolved Items Regression Check",
                "Verify whether each failed item from the previous round is now genuinely fixed",
                "without introducing regressions (do NOT oscillate on already-passing subjective style):",
                "",
            ]
        )
        for item in prior_failed_items:
            lines.append(f"- {item}")

    lines.extend(
        [
            "",
            "## 5. Required Output Format (Strict JSON)",
            "",
            "Return a single JSON object matching this exact schema so the orchestrator can record",
            "your verdict and destroy this judge instance immediately after:",
            "",
            "```json",
            "{",
            '  "score": 0,',
            '  "verdict": "accept | replan | escalate",',
            '  "summary": "Concise, evidence-backed overall judgment",',
            '  "blind_issues": [',
            '    {"severity": "critical|major|minor", "area": "ui|ux|perf|logic", "description": "...", "location": "..."}',
            "  ],",
            '  "criterion_judgments": [',
            '    {"criterion_id": "ac-01", "status": "pass|fail|blocked", "evidence": "...", "issue": ""}',
            "  ],",
            '  "completed_milestones": ["Milestone title genuinely verified as complete"],',
            '  "met_criteria": ["ac-01"],',
            '  "gaps": ["Concrete defect to fix in the next round"],',
            '  "next_plan_rationale": "What the next round must target if verdict is replan"',
            "}",
            "```",
            "",
            "Rules:",
            "- Any `MUST PASS` criterion that is `fail`, `blocked`, or omitted, or any `critical` blind issue, MUST NOT receive `accept`.",
            *(
                ["- `reject_major_blind_issues` is enabled: any `major` blind issue also blocks `accept`."]
                if reject_major_blind_issues
                else []
            ),
            "- Only include a milestone in `completed_milestones` if you directly verified it is genuinely done.",
            "- Never fabricate observations you did not directly verify; mark unverifiable visual/runtime items as `blocked`.",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"
