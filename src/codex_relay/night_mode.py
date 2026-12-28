"""Unattended night-mode guardrails: wall-clock deadlines, Git branch safety, and morning reports."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
from typing import Any

from codex_relay.state import CheckpointState


@dataclass
class NightModeConfig:
    """Boundaries and safety guardrails for unattended overnight runs."""

    enabled: bool = False
    stop_at: str | None = None  # Local HH:MM wall-clock cutoff (e.g. "08:00")
    max_runtime_hours: float | None = None
    max_retries_per_step: int | None = None
    max_iterations: int | None = None
    max_quota_wait_hours: float = 6.0
    quota_resume_buffer_sec: float = 45.0
    pause_on_approval: bool = True
    pause_on_budget_limit: bool = True
    pause_at_used_percent: float | None = None
    git_branch_guard: bool = True
    protected_branches: tuple[str, ...] = ("main", "master")
    branch_prefix: str = "codex-relay/night"
    generate_morning_report: bool = True
    transient_max_retries: int = 3
    transient_backoff_base_sec: float = 30.0
    ui_poll_interval_sec: float = 5.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "NightModeConfig":
        if not isinstance(data, dict):
            return cls()
        raw_protected = data.get("protected_branches")
        if isinstance(raw_protected, (list, tuple)) and raw_protected:
            protected = tuple(str(x).strip() for x in raw_protected if str(x).strip())
        else:
            protected = ("main", "master")

        stop_at = str(data["stop_at"]).strip() if data.get("stop_at") is not None else None
        if stop_at == "":
            stop_at = None
        if stop_at is not None:
            _parse_hhmm(stop_at)  # validate early

        max_runtime = float(data["max_runtime_hours"]) if data.get("max_runtime_hours") is not None else None
        if max_runtime is not None and max_runtime <= 0:
            raise ValueError("night_mode.max_runtime_hours must be > 0.")

        max_retries = int(data["max_retries_per_step"]) if data.get("max_retries_per_step") is not None else None
        if max_retries is not None and max_retries < 0:
            raise ValueError("night_mode.max_retries_per_step must be >= 0.")

        max_iter = int(data["max_iterations"]) if data.get("max_iterations") is not None else None
        if max_iter is not None and max_iter < 1:
            raise ValueError("night_mode.max_iterations must be >= 1.")

        pause_pct = float(data["pause_at_used_percent"]) if data.get("pause_at_used_percent") is not None else None
        if pause_pct is not None and not (1.0 <= pause_pct <= 100.0):
            raise ValueError("night_mode.pause_at_used_percent must be between 1 and 100.")

        return cls(
            enabled=bool(data.get("enabled", True)),
            stop_at=stop_at,
            max_runtime_hours=max_runtime,
            max_retries_per_step=max_retries,
            max_iterations=max_iter,
            max_quota_wait_hours=max(0.0, float(data.get("max_quota_wait_hours", 6.0))),
            quota_resume_buffer_sec=max(0.0, float(data.get("quota_resume_buffer_sec", 45.0))),
            pause_on_approval=bool(data.get("pause_on_approval", True)),
            pause_on_budget_limit=bool(data.get("pause_on_budget_limit", True)),
            pause_at_used_percent=pause_pct,
            git_branch_guard=bool(data.get("git_branch_guard", True)),
            protected_branches=protected,
            branch_prefix=str(data.get("branch_prefix") or "codex-relay/night").strip(),
            generate_morning_report=bool(data.get("generate_morning_report", True)),
            transient_max_retries=max(0, int(data.get("transient_max_retries", 3))),
            transient_backoff_base_sec=max(1.0, float(data.get("transient_backoff_base_sec", 30.0))),
            ui_poll_interval_sec=max(0.5, float(data.get("ui_poll_interval_sec", 5.0))),
        )


@dataclass(frozen=True)
class GitBranchGuardResult:
    """Outcome of checking or switching away from a protected Git branch."""

    is_git_repo: bool
    switched: bool = False
    original_branch: str | None = None
    active_branch: str | None = None
    base_commit: str | None = None
    message: str = ""


def _parse_hhmm(value: str) -> tuple[int, int]:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid stop_at time '{value}'; expected HH:MM (24-hour format).")
    hour = int(parts[0])
    minute = int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid stop_at time '{value}'; hour must be 00-23 and minute 00-59.")
    return hour, minute


def resolve_deadline_epoch(
    cfg: NightModeConfig,
    *,
    started_at: datetime | None = None,
) -> tuple[float | None, str | None]:
    """Compute the earliest effective UTC Unix epoch deadline from stop_at and max_runtime_hours."""
    if not cfg.enabled:
        return None, None

    ref = started_at if started_at is not None else datetime.now().astimezone()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    candidates: list[tuple[float, str]] = []
    if cfg.stop_at:
        hour, minute = _parse_hhmm(cfg.stop_at)
        cutoff = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
        # If cutoff already passed (or is < 60s away), schedule for next day (handles overnight runs).
        if cutoff.timestamp() <= ref.timestamp() + 60.0:
            cutoff += timedelta(days=1)
        candidates.append((cutoff.timestamp(), f"stop_at={cfg.stop_at}"))

    if cfg.max_runtime_hours is not None and cfg.max_runtime_hours > 0:
        limit_dt = ref + timedelta(hours=cfg.max_runtime_hours)
        candidates.append((limit_dt.timestamp(), f"max_runtime_hours={cfg.max_runtime_hours:g}h"))

    if not candidates:
        return None, None
    candidates.sort(key=lambda item: item[0])
    return candidates[0]


def _run_git(args: list[str], cwd: Path, timeout_sec: float = 20.0) -> subprocess.CompletedProcess[str] | None:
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


def ensure_safe_night_branch(
    cwd: str | Path | None,
    *,
    protected_branches: tuple[str, ...] = ("main", "master"),
    branch_prefix: str = "codex-relay/night",
    now: datetime | None = None,
) -> GitBranchGuardResult:
    """Ensure overnight execution does not modify protected branches directly; auto-branch if needed."""
    if not cwd:
        return GitBranchGuardResult(is_git_repo=False, message="No working directory specified.")
    work_dir = Path(cwd).expanduser().resolve()
    if not work_dir.is_dir():
        return GitBranchGuardResult(is_git_repo=False, message=f"Working directory not found: {work_dir}")

    inside = _run_git(["rev-parse", "--is-inside-work-tree"], work_dir)
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return GitBranchGuardResult(is_git_repo=False, message="Not a git repository; branch guard skipped.")

    branch_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], work_dir)
    head_proc = _run_git(["rev-parse", "--short", "HEAD"], work_dir)
    current_branch = branch_proc.stdout.strip() if branch_proc and branch_proc.returncode == 0 else None
    base_commit = head_proc.stdout.strip() if head_proc and head_proc.returncode == 0 else None

    if not current_branch:
        return GitBranchGuardResult(
            is_git_repo=True,
            switched=False,
            original_branch=None,
            active_branch=None,
            base_commit=base_commit,
            message="Repository has no commits/branch yet; skipped branch switch.",
        )

    protected_set = {b.strip().lower() for b in protected_branches if b.strip()}
    if current_branch.lower() not in protected_set:
        return GitBranchGuardResult(
            is_git_repo=True,
            switched=False,
            original_branch=current_branch,
            active_branch=current_branch,
            base_commit=base_commit,
            message=f"Already on non-protected branch '{current_branch}'.",
        )

    ref = now if now is not None else datetime.now().astimezone()
    candidate = f"{branch_prefix.rstrip('/')}-{ref.strftime('%Y%m%d-%H%M')}"
    exists_proc = _run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{candidate}"], work_dir)
    if exists_proc is not None and exists_proc.returncode == 0:
        candidate = f"{branch_prefix.rstrip('/')}-{ref.strftime('%Y%m%d-%H%M%S')}"

    switch_proc = _run_git(["checkout", "-b", candidate], work_dir)
    if switch_proc is None or switch_proc.returncode != 0:
        err = (switch_proc.stderr if switch_proc else "git checkout failed").strip()
        raise RuntimeError(
            f"Git branch guard failed to switch off protected branch '{current_branch}' to '{candidate}': {err}"
        )

    return GitBranchGuardResult(
        is_git_repo=True,
        switched=True,
        original_branch=current_branch,
        active_branch=candidate,
        base_commit=base_commit,
        message=f"Auto-switched from protected branch '{current_branch}' to '{candidate}' (base={base_commit or 'HEAD'}).",
    )


def render_morning_report(
    state: CheckpointState,
    *,
    cwd: str | Path | None = None,
    checkpoint_path: Path | None = None,
) -> str:
    """Render a clear Chinese/bilingual morning briefing report after an unattended run."""
    total_steps = len(state.steps)
    passed_steps = sum(1 for r in state.steps.values() if r.status == "passed")
    failed_steps = sum(1 for r in state.steps.values() if r.status == "failed")
    pending_steps = total_steps - passed_steps - failed_steps
    total_attempts = sum(len(r.attempts) for r in state.steps.values())
    rework_count = sum(max(0, len(r.attempts) - 1) for r in state.steps.values())
    quota_waits = list(state.quota_waits or [])
    total_quota_wait_min = sum(float(w.get("wait_seconds", 0.0)) for w in quota_waits) / 60.0

    status_labels = {
        "completed": "✅ 全部完成 (completed)",
        "paused_approval": "⏸️ 等待人工审批已暂停 (paused_approval)",
        "paused_quota": "⏸️ 额度限制已暂停 (paused_quota)",
        "paused_ambiguous": "⏸️ 多会话归属不明已暂停 (paused_ambiguous)",
        "stopped_deadline": "⏰ 到达夜间截止时间自动收尾 (stopped_deadline)",
        "waiting_quota": "⏳ 等待额度恢复中 (waiting_quota)",
        "failed": "❌ 遇到错误已停止 (failed)",
    }
    status_display = status_labels.get(state.status, f"`{state.status}`")

    lines = [
        f"# Codex Relay 晨间验收报告：{state.plan_name}",
        "",
        f"- **最终状态**：{status_display}",
        f"- **完成进度**：`{passed_steps}/{total_steps}` 通过（失败 `{failed_steps}`，未执行 `{pending_steps}`）",
        f"- **执行与返工**：总尝试 `{total_attempts}` 次，自动返工 `{rework_count}` 次",
        f"- **额度等待**：`{len(quota_waits)}` 次（累计等待 `{total_quota_wait_min:.1f}` 分钟）",
        f"- **运行时间**：`{state.created_at}` → `{state.updated_at}`",
        f"- **绑定会话**：`{state.thread_id or 'auto'}`",
    ]
    if state.git_branch:
        base_info = f"（基准分支 `{state.git_base_branch or '-'}` @ `{state.git_base_commit or '-'}`）"
        lines.append(f"- **Git 托管分支**：`{state.git_branch}` {base_info}")
    if state.pause_reason:
        lines.append(f"- **暂停/收尾原因**：{state.pause_reason}")
    if state.last_quota:
        primary = state.last_quota.get("primary") or {}
        if isinstance(primary, dict) and primary.get("used_percent") is not None:
            reset_iso = primary.get("resets_at_iso") or "-"
            lines.append(
                f"- **最近额度快照**：已用 `{primary['used_percent']:.1f}%`（预计重置 `{reset_iso}`）"
            )
    lines.append("")

    lines.extend(
        [
            "## 任务步骤明细",
            "",
            "| 步骤 | 状态 | 尝试次数 | 最后轮次状态 | 本地验收 | 备注/错误 |",
            "| :--- | :--- | :---: | :--- | :--- | :--- |",
        ]
    )
    for rec in state.steps.values():
        last_att = rec.attempts[-1] if rec.attempts else None
        last_turn = last_att.turn_status if last_att else "-"
        if last_att and last_att.verify_passed is not None:
            verify = "PASS" if last_att.verify_passed else f"FAIL ({last_att.verify_exit_code})"
        else:
            verify = "-"
        note = (last_att.error or "").replace("\n", " ")[:100] if last_att and last_att.error else "-"
        lines.append(
            f"| `{rec.step_id}` ({rec.title}) | **{rec.status}** | {len(rec.attempts)} | `{last_turn}` | {verify} | {note} |"
        )
    lines.append("")

    if quota_waits:
        lines.extend(["## 额度等待与自动续跑记录", ""])
        for idx, qw in enumerate(quota_waits, start=1):
            lines.append(
                f"{idx}. `{qw.get('started_at', '-')}` 触发等待（{qw.get('reason', '-')}），"
                f"计划等待 `{float(qw.get('wait_seconds', 0.0)) / 60.0:.1f}` 分钟，"
                f"预计恢复 `{qw.get('resume_at', '-')}`，结果：`{qw.get('outcome', 'resumed')}`"
            )
        lines.append("")

    if cwd:
        work_dir = Path(cwd).expanduser().resolve()
        status_proc = _run_git(["status", "--short"], work_dir)
        stat_proc = _run_git(["diff", "--stat"], work_dir)
        if status_proc and status_proc.returncode == 0:
            lines.extend(["## Git 改动概览", ""])
            if status_proc.stdout.strip():
                lines.extend(["```text", status_proc.stdout.rstrip(), "```", ""])
            else:
                lines.extend(["_(工作区无未提交改动)_", ""])
            if stat_proc and stat_proc.returncode == 0 and stat_proc.stdout.strip():
                lines.extend(["```text", stat_proc.stdout.rstrip(), "```", ""])

    lines.extend(["## 醒来后的下一步建议", ""])
    if state.status != "completed" and checkpoint_path is not None and state.plan_path:
        lines.append(
            f"- 继续执行剩余步骤：`codex-relay run \"{state.plan_path}\" --resume \"{checkpoint_path}\"`"
        )
    if state.git_branch and state.git_base_branch and state.git_branch != state.git_base_branch:
        lines.append(
            f"- 审查整晚代码改动：`git diff {state.git_base_branch}...{state.git_branch}`"
        )
        lines.append(
            f"- 确认无误后合并回主分支：`git checkout {state.git_base_branch} && git merge {state.git_branch}`"
        )
    if state.status == "completed":
        lines.append("- 所有计划步骤已通过，可直接检查测试结果并合入代码。")
    lines.append("")
    return "\n".join(lines)
