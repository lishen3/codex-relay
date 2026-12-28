"""Atomic checkpoint persistence and run report rendering."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class AttemptRecord:
    attempt: int
    prompt_preview: str
    turn_status: str
    turn_id: str | None = None
    duration_ms: int | None = None
    elapsed_wall_sec: float = 0.0
    tool_calls_count: int = 0
    reply_excerpt: str = ""
    verify_passed: bool | None = None
    verify_exit_code: int | None = None
    verify_excerpt: str = ""
    error: str | None = None
    error_fingerprint: str | None = None
    diff_fingerprint: str | None = None
    timestamp: str = field(default_factory=utc_now_iso)


@dataclass
class StepRecord:
    step_id: str
    title: str
    status: str = "pending"  # pending | running | passed | failed | skipped
    fingerprint: str | None = None
    attempts: list[AttemptRecord] = field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None


@dataclass
class CheckpointState:
    run_id: str
    plan_name: str
    plan_path: str | None
    driver_name: str
    thread_id: str | None = None
    rollout_path: str | None = None
    status: str = "running"  # running | completed | failed | aborted | waiting_quota | paused_approval | paused_quota | paused_ambiguous | stopped_deadline
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    steps: dict[str, StepRecord] = field(default_factory=dict)
    night_mode_enabled: bool = False
    pause_reason: str | None = None
    git_branch: str | None = None
    git_base_branch: str | None = None
    git_base_commit: str | None = None
    morning_report_path: str | None = None
    last_quota: dict[str, Any] | None = None
    quota_waits: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "plan_name": self.plan_name,
            "plan_path": self.plan_path,
            "driver_name": self.driver_name,
            "thread_id": self.thread_id,
            "rollout_path": self.rollout_path,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "night_mode_enabled": self.night_mode_enabled,
            "pause_reason": self.pause_reason,
            "git_branch": self.git_branch,
            "git_base_branch": self.git_base_branch,
            "git_base_commit": self.git_base_commit,
            "morning_report_path": self.morning_report_path,
            "last_quota": self.last_quota,
            "quota_waits": list(self.quota_waits),
            "steps": {sid: asdict(rec) for sid, rec in self.steps.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CheckpointState":
        attempt_fields = set(AttemptRecord.__dataclass_fields__.keys())
        steps: dict[str, StepRecord] = {}
        for sid, raw in (data.get("steps") or {}).items():
            attempts = [
                AttemptRecord(**{k: v for k, v in a.items() if k in attempt_fields})
                for a in (raw.get("attempts") or [])
                if isinstance(a, dict)
            ]
            steps[sid] = StepRecord(
                step_id=raw.get("step_id", sid),
                title=raw.get("title", sid),
                status=raw.get("status", "pending"),
                fingerprint=raw.get("fingerprint"),
                attempts=attempts,
                started_at=raw.get("started_at"),
                finished_at=raw.get("finished_at"),
            )
        return cls(
            run_id=str(data["run_id"]),
            plan_name=str(data["plan_name"]),
            plan_path=data.get("plan_path"),
            driver_name=str(data.get("driver_name", "unknown")),
            thread_id=data.get("thread_id"),
            rollout_path=data.get("rollout_path"),
            status=str(data.get("status", "running")),
            created_at=str(data.get("created_at", utc_now_iso())),
            updated_at=str(data.get("updated_at", utc_now_iso())),
            steps=steps,
            night_mode_enabled=bool(data.get("night_mode_enabled", False)),
            pause_reason=data.get("pause_reason"),
            git_branch=data.get("git_branch"),
            git_base_branch=data.get("git_base_branch"),
            git_base_commit=data.get("git_base_commit"),
            morning_report_path=data.get("morning_report_path"),
            last_quota=data.get("last_quota") if isinstance(data.get("last_quota"), dict) else None,
            quota_waits=list(data.get("quota_waits") or []),
        )


def save_checkpoint(state: CheckpointState, path: Path) -> None:
    """Atomically write checkpoint JSON to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    state.updated_at = utc_now_iso()
    payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=".checkpoint.tmp.",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def load_checkpoint(path: Path) -> CheckpointState:
    data = json.loads(path.read_text(encoding="utf-8"))
    return CheckpointState.from_dict(data)


def render_markdown_report(state: CheckpointState) -> str:
    """Render a clean human-readable Markdown run summary."""
    lines = [
        f"# codex-relay Run Report: {state.plan_name}",
        "",
        f"- **Run ID**: `{state.run_id}`",
        f"- **Status**: `{state.status}`",
        f"- **Driver**: `{state.driver_name}`",
        f"- **Thread ID**: `{state.thread_id or 'auto'}`",
        f"- **Created**: `{state.created_at}`",
        f"- **Updated**: `{state.updated_at}`",
        "",
        "## Steps",
        "",
        "| Step | Status | Attempts | Last Turn | Verify |",
        "| :--- | :--- | :---: | :--- | :--- |",
    ]
    for rec in state.steps.values():
        last_turn = rec.attempts[-1].turn_status if rec.attempts else "-"
        if rec.attempts and rec.attempts[-1].verify_passed is not None:
            verify = "PASS" if rec.attempts[-1].verify_passed else f"FAIL ({rec.attempts[-1].verify_exit_code})"
        else:
            verify = "-"
        lines.append(
            f"| `{rec.step_id}` ({rec.title}) | **{rec.status}** | {len(rec.attempts)} | `{last_turn}` | {verify} |"
        )
    lines.append("")
    for rec in state.steps.values():
        if not rec.attempts:
            continue
        lines.append(f"### Step `{rec.step_id}` — {rec.title}")
        for att in rec.attempts:
            dur = f"{att.duration_ms / 1000:.1f}s" if att.duration_ms is not None else f"{att.elapsed_wall_sec:.1f}s"
            lines.append(
                f"- Attempt {att.attempt}: turn=`{att.turn_status}`, duration={dur}, tools={att.tool_calls_count}"
            )
            if att.error:
                lines.append(f"  - Error: `{att.error}`")
            if att.reply_excerpt:
                excerpt = att.reply_excerpt.replace("\n", " ")[:240]
                lines.append(f"  - Reply: {excerpt}")
        lines.append("")
    return "\n".join(lines)
