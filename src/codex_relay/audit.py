"""Objective post-execution audit bundle collector for autonomous completion review."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any

from codex_relay.state import load_checkpoint, utc_now_iso
from codex_relay.verifier import run_verification


@dataclass
class AuditCheckSpec:
    """Definition of one local verification check run during post-round auditing."""

    name: str
    cmd: str
    required: bool = True
    timeout_sec: float = 300.0
    cwd: str | None = None


@dataclass
class AuditCheckResult:
    """Structured outcome of a single audit verification check."""

    name: str
    cmd: str
    required: bool
    passed: bool
    exit_code: int
    duration_sec: float
    timed_out: bool = False
    output_excerpt: str = ""


@dataclass
class EvidenceArtifact:
    """External runtime/visual artifact (screenshot, FPS log, trace) attached for acceptance judging."""

    path: str
    kind: str = "artifact"  # "screenshot" | "fps_log" | "video" | "report" | "artifact"
    description: str = ""
    exists: bool = True
    size_bytes: int = 0


@dataclass
class AuditBundle:
    """Objective workspace + check + checkpoint + visual evidence snapshot for reviewers."""

    audit_id: str
    cwd: str
    created_at: str = field(default_factory=utc_now_iso)
    is_git_repo: bool = False
    git_branch: str | None = None
    git_head: str | None = None
    git_status_short: str = ""
    changed_files: list[str] = field(default_factory=list)
    git_diff_stat: str = ""
    git_diff_check_passed: bool = True
    git_diff_check_output: str = ""
    git_diff_excerpt: str = ""
    checks: list[AuditCheckResult] = field(default_factory=list)
    all_required_checks_passed: bool = True
    checkpoint_summary: dict[str, Any] | None = None
    checkpoint_passed: bool | None = None
    evidence_artifacts: list[EvidenceArtifact] = field(default_factory=list)
    missing_evidence_artifacts: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AuditBundle":
        checks = [
            AuditCheckResult(
                name=str(c["name"]),
                cmd=str(c["cmd"]),
                required=bool(c.get("required", True)),
                passed=bool(c.get("passed", False)),
                exit_code=int(c.get("exit_code", 1)),
                duration_sec=float(c.get("duration_sec", 0.0)),
                timed_out=bool(c.get("timed_out", False)),
                output_excerpt=str(c.get("output_excerpt", "")),
            )
            for c in (data.get("checks") or [])
        ]
        artifacts = [
            EvidenceArtifact(
                path=str(a["path"]),
                kind=str(a.get("kind", "artifact")),
                description=str(a.get("description", "")),
                exists=bool(a.get("exists", True)),
                size_bytes=int(a.get("size_bytes", 0)),
            )
            for a in (data.get("evidence_artifacts") or [])
        ]
        cp_summary = data.get("checkpoint_summary")
        cp_passed = data.get("checkpoint_passed")
        if cp_passed is None and isinstance(cp_summary, dict):
            cp_passed = (
                str(cp_summary.get("status", "")) == "completed"
                and int(cp_summary.get("failed_steps", 0)) == 0
            )
        missing_arts = data.get("missing_evidence_artifacts")
        if missing_arts is None:
            missing_arts = [a.path for a in artifacts if not a.exists]
        return cls(
            audit_id=str(data["audit_id"]),
            cwd=str(data["cwd"]),
            created_at=str(data.get("created_at") or utc_now_iso()),
            is_git_repo=bool(data.get("is_git_repo", False)),
            git_branch=data.get("git_branch"),
            git_head=data.get("git_head"),
            git_status_short=str(data.get("git_status_short", "")),
            changed_files=[str(p) for p in (data.get("changed_files") or [])],
            git_diff_stat=str(data.get("git_diff_stat", "")),
            git_diff_check_passed=bool(data.get("git_diff_check_passed", True)),
            git_diff_check_output=str(data.get("git_diff_check_output", "")),
            git_diff_excerpt=str(data.get("git_diff_excerpt", "")),
            checks=checks,
            all_required_checks_passed=bool(data.get("all_required_checks_passed", True)),
            checkpoint_summary=cp_summary,
            checkpoint_passed=bool(cp_passed) if cp_passed is not None else None,
            evidence_artifacts=artifacts,
            missing_evidence_artifacts=[str(x) for x in missing_arts],
            notes=str(data.get("notes", "")),
        )


def _run_git(args: list[str], cwd: Path, timeout_sec: float = 30.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout_sec,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def normalize_check_specs(raw_checks: list[AuditCheckSpec | dict[str, Any] | str] | None) -> list[AuditCheckSpec]:
    """Normalize heterogeneous check specifications into AuditCheckSpec items."""
    specs: list[AuditCheckSpec] = []
    if not raw_checks:
        return specs
    for idx, item in enumerate(raw_checks, start=1):
        if isinstance(item, AuditCheckSpec):
            specs.append(item)
        elif isinstance(item, str):
            cmd = item.strip()
            if cmd:
                specs.append(AuditCheckSpec(name=f"check-{idx:02d}", cmd=cmd))
        elif isinstance(item, dict):
            cmd = str(item.get("cmd") or item.get("command") or "").strip()
            if not cmd:
                raise ValueError(f"Audit check #{idx} requires a non-empty 'cmd'.")
            name = str(item.get("name") or f"check-{idx:02d}").strip()
            specs.append(
                AuditCheckSpec(
                    name=name,
                    cmd=cmd,
                    required=bool(item.get("required", True)),
                    timeout_sec=float(item.get("timeout_sec", 300.0)),
                    cwd=str(item["cwd"]) if item.get("cwd") else None,
                )
            )
        else:
            raise ValueError(f"Unsupported audit check item type: {type(item).__name__}")
    return specs


def _parse_changed_files(status_short: str) -> list[str]:
    files: list[str] = []
    for line in status_short.splitlines():
        if not line.strip():
            continue
        entry = line[3:].strip() if len(line) >= 4 else line.strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        if entry:
            files.append(entry)
    return files


def _summarize_checkpoint(checkpoint_path: Path) -> dict[str, Any]:
    state = load_checkpoint(checkpoint_path)
    step_items = []
    passed = 0
    failed = 0
    total_attempts = 0
    for sid, rec in state.steps.items():
        if rec.status == "passed":
            passed += 1
        elif rec.status == "failed":
            failed += 1
        total_attempts += len(rec.attempts)
        last_reply = rec.attempts[-1].reply_excerpt if rec.attempts else ""
        last_error = rec.attempts[-1].error if rec.attempts else None
        step_items.append(
            {
                "step_id": sid,
                "title": rec.title,
                "status": rec.status,
                "attempts": len(rec.attempts),
                "last_reply_excerpt": last_reply,
                "last_error": last_error,
            }
        )
    return {
        "run_id": state.run_id,
        "plan_name": state.plan_name,
        "status": state.status,
        "thread_id": state.thread_id,
        "passed_steps": passed,
        "failed_steps": failed,
        "total_steps": len(state.steps),
        "total_attempts": total_attempts,
        "steps": step_items,
    }


def normalize_evidence_artifacts(
    raw_artifacts: list[EvidenceArtifact | dict[str, Any] | str] | None,
) -> list[EvidenceArtifact]:
    """Normalize and stat external visual/runtime evidence artifacts."""
    items: list[EvidenceArtifact] = []
    if not raw_artifacts:
        return items
    for raw in raw_artifacts:
        if isinstance(raw, EvidenceArtifact):
            p = Path(raw.path).expanduser()
            exists = p.is_file()
            size = p.stat().st_size if exists else 0
            items.append(
                EvidenceArtifact(
                    path=str(p.resolve()) if exists else raw.path,
                    kind=raw.kind,
                    description=raw.description,
                    exists=exists,
                    size_bytes=size,
                )
            )
        elif isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            p = Path(text).expanduser()
            exists = p.is_file()
            size = p.stat().st_size if exists else 0
            suffix = p.suffix.lower()
            kind = "screenshot" if suffix in {".png", ".jpg", ".jpeg", ".webp"} else "artifact"
            items.append(
                EvidenceArtifact(
                    path=str(p.resolve()) if exists else text,
                    kind=kind,
                    exists=exists,
                    size_bytes=size,
                )
            )
        elif isinstance(raw, dict):
            raw_path = str(raw.get("path") or "").strip()
            if not raw_path:
                continue
            p = Path(raw_path).expanduser()
            exists = p.is_file()
            size = p.stat().st_size if exists else 0
            items.append(
                EvidenceArtifact(
                    path=str(p.resolve()) if exists else raw_path,
                    kind=str(raw.get("kind") or "artifact").strip(),
                    description=str(raw.get("description") or "").strip(),
                    exists=exists,
                    size_bytes=size,
                )
            )
        else:
            raise ValueError(f"Unsupported evidence artifact type: {type(raw).__name__}")
    return items


def collect_audit_bundle(
    cwd: str | Path,
    *,
    checks: list[AuditCheckSpec | dict[str, Any] | str] | None = None,
    checkpoint_path: str | Path | None = None,
    evidence_artifacts: list[EvidenceArtifact | dict[str, Any] | str] | None = None,
    base_ref: str | None = None,
    max_diff_chars: int = 16000,
    notes: str = "",
) -> AuditBundle:
    """Collect objective git diff, local check results, and checkpoint summary for review."""
    work_dir = Path(cwd).expanduser().resolve()
    if not work_dir.is_dir():
        raise FileNotFoundError(f"Audit working directory not found: {work_dir}")

    audit_id = datetime.now(timezone.utc).strftime("audit_%Y%m%dT%H%M%S_%fZ")
    bundle = AuditBundle(audit_id=audit_id, cwd=str(work_dir), notes=notes.strip())

    # 1. Inspect git state if inside a git repository
    inside = _run_git(["rev-parse", "--is-inside-work-tree"], work_dir)
    if inside is not None and inside.returncode == 0 and inside.stdout.strip() == "true":
        bundle.is_git_repo = True
        branch_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], work_dir)
        if branch_proc and branch_proc.returncode == 0:
            bundle.git_branch = branch_proc.stdout.strip()
        head_proc = _run_git(["rev-parse", "--short", "HEAD"], work_dir)
        if head_proc and head_proc.returncode == 0:
            bundle.git_head = head_proc.stdout.strip()

        status_proc = _run_git(["status", "--short"], work_dir)
        if status_proc and status_proc.returncode == 0:
            bundle.git_status_short = status_proc.stdout.rstrip()
            bundle.changed_files = _parse_changed_files(bundle.git_status_short)

        diff_target = [f"{base_ref}...HEAD"] if base_ref else []
        stat_proc = _run_git(["diff", "--stat", *diff_target], work_dir)
        if stat_proc and stat_proc.returncode == 0:
            bundle.git_diff_stat = stat_proc.stdout.rstrip()

        check_proc = _run_git(["diff", "--check", *diff_target], work_dir)
        if check_proc is not None:
            bundle.git_diff_check_passed = check_proc.returncode == 0
            combined_check = "\n".join(
                p for p in (check_proc.stdout.strip(), check_proc.stderr.strip()) if p
            )
            bundle.git_diff_check_output = combined_check[:2000]

        diff_proc = _run_git(["diff", *diff_target], work_dir)
        if diff_proc and diff_proc.returncode == 0:
            raw_diff = diff_proc.stdout
            if max_diff_chars > 0 and len(raw_diff) > max_diff_chars:
                bundle.git_diff_excerpt = raw_diff[:max_diff_chars] + "\n... (diff truncated)"
            else:
                bundle.git_diff_excerpt = raw_diff

    # 2. Execute verification check matrix
    specs = normalize_check_specs(checks)
    all_req_ok = True
    for spec in specs:
        res = run_verification(
            spec.cmd,
            cwd=spec.cwd or work_dir,
            timeout_sec=spec.timeout_sec,
        )
        excerpt = res.error_excerpt(1200) if not res.passed else (res.stdout_tail[-800:] or res.stderr_tail[-400:])
        bundle.checks.append(
            AuditCheckResult(
                name=spec.name,
                cmd=spec.cmd,
                required=spec.required,
                passed=res.passed,
                exit_code=res.exit_code,
                duration_sec=round(res.duration_sec, 3),
                timed_out=res.timed_out,
                output_excerpt=excerpt,
            )
        )
        if spec.required and not res.passed:
            all_req_ok = False
    bundle.all_required_checks_passed = all_req_ok

    # 3. Summarize optional checkpoint
    if checkpoint_path is not None:
        cp = Path(checkpoint_path).expanduser().resolve()
        if cp.is_file():
            cs = _summarize_checkpoint(cp)
            bundle.checkpoint_summary = cs
            bundle.checkpoint_passed = (
                cs.get("status") == "completed" and int(cs.get("failed_steps", 0)) == 0
            )
        else:
            bundle.checkpoint_passed = False

    # 4. Attach optional visual/runtime evidence artifacts
    bundle.evidence_artifacts = normalize_evidence_artifacts(evidence_artifacts)
    bundle.missing_evidence_artifacts = [art.path for art in bundle.evidence_artifacts if not art.exists]

    return bundle


def render_audit_markdown(bundle: AuditBundle) -> str:
    """Render an AuditBundle into a human- and agent-readable Markdown review sheet."""
    lines = [
        f"# Audit Bundle: {bundle.audit_id}",
        "",
        f"- **Working Directory**: `{bundle.cwd}`",
        f"- **Captured At**: `{bundle.created_at}`",
        f"- **Git Repo**: `{bundle.is_git_repo}`"
        + (f" (branch=`{bundle.git_branch}`, head=`{bundle.git_head}`)" if bundle.is_git_repo else ""),
        f"- **Git Diff Check**: `{'PASS' if bundle.git_diff_check_passed else 'FAIL'}`",
        f"- **Required Checks Passed**: `{'YES' if bundle.all_required_checks_passed else 'NO'}`",
        *(
            [f"- **Checkpoint Passed**: `{'YES' if bundle.checkpoint_passed else 'NO'}`"]
            if bundle.checkpoint_passed is not None
            else []
        ),
        *(
            [f"- **Missing Evidence Artifacts**: `{len(bundle.missing_evidence_artifacts)}`"]
            if bundle.missing_evidence_artifacts
            else []
        ),
        "",
    ]
    if bundle.notes:
        lines.extend(["## Notes", "", bundle.notes, ""])

    if bundle.checkpoint_summary:
        cs = bundle.checkpoint_summary
        lines.extend(
            [
                "## Relay Checkpoint Summary",
                "",
                f"- Run `{cs['run_id']}` (`{cs['plan_name']}`): status=`{cs['status']}`, "
                f"passed=`{cs['passed_steps']}/{cs['total_steps']}`, attempts=`{cs['total_attempts']}`",
                "",
            ]
        )

    lines.extend(["## Verification Checks", ""])
    if bundle.checks:
        lines.append("| Check | Required | Result | Exit | Duration |")
        lines.append("|---|:---:|:---:|---:|---:|")
        for c in bundle.checks:
            lines.append(
                f"| `{c.name}` | {'yes' if c.required else 'no'} | "
                f"{'PASS' if c.passed else 'FAIL'} | {c.exit_code} | {c.duration_sec:.2f}s |"
            )
        lines.append("")
        for c in bundle.checks:
            if not c.passed and c.output_excerpt:
                lines.extend([f"### Failure Excerpt: `{c.name}`", "", "```", c.output_excerpt, "```", ""])
    else:
        lines.extend(["_(No local checks configured.)_", ""])

    if bundle.evidence_artifacts:
        lines.extend(["## Attached Evidence Artifacts", ""])
        for art in bundle.evidence_artifacts:
            status_tag = f"{art.size_bytes} B" if art.exists else "MISSING"
            desc = f" — {art.description}" if art.description else ""
            lines.append(f"- **[{art.kind}]** `{art.path}` ({status_tag}){desc}")
        lines.append("")

    if bundle.is_git_repo:
        lines.extend(["## Git Changes", ""])
        if bundle.git_status_short:
            lines.extend(["```text", bundle.git_status_short, "```", ""])
        else:
            lines.extend(["_(Working tree clean.)_", ""])
        if bundle.git_diff_stat:
            lines.extend(["### Diff Stat", "", "```text", bundle.git_diff_stat, "```", ""])
        if bundle.git_diff_excerpt:
            lines.extend(["### Diff Excerpt", "", "```diff", bundle.git_diff_excerpt, "```", ""])

    return "\n".join(lines).rstrip() + "\n"


def save_audit_bundle(bundle: AuditBundle, output_dir: Path, prefix: str | None = None) -> tuple[Path, Path]:
    """Atomically persist an AuditBundle as JSON and Markdown."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = prefix or bundle.audit_id
    json_path = output_dir / f"{stem}.audit.json"
    md_path = output_dir / f"{stem}.audit.md"

    tmp_json = json_path.with_suffix(".json.tmp")
    tmp_json.write_text(json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_json.replace(json_path)

    tmp_md = md_path.with_suffix(".md.tmp")
    tmp_md.write_text(render_audit_markdown(bundle), encoding="utf-8")
    tmp_md.replace(md_path)
    return json_path, md_path
