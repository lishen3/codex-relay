"""Multi-step relay plan definitions and YAML/JSON loader."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from codex_relay.night_mode import NightModeConfig
from codex_relay.notifier import NotificationConfig


DEFAULT_RETRY_TEMPLATE = (
    "Local verification failed for step '{step_id}' (exit code {exit_code}).\n"
    "Command: `{verify_cmd}`\n"
    "Error output:\n```\n{error_excerpt}\n```\n"
    "Please diagnose and fix the failure cleanly without relaxing tests or safety thresholds, "
    "then summarize what was fixed."
)


@dataclass
class PlanStep:
    """One atomic step dispatched to Codex in sequence."""

    id: str
    prompt: str
    title: str = ""
    verify_cmd: str | None = None
    verify_cwd: str | None = None
    verify_timeout_sec: float = 300.0
    max_retries: int = 2
    timeout_sec: float = 1800.0
    start_ack_timeout_sec: float = 45.0
    stop_on_fail: bool = True
    retry_prompt_template: str = DEFAULT_RETRY_TEMPLATE
    require_reply_contains: list[str] = field(default_factory=list)

    def display_title(self) -> str:
        return self.title or self.id

    def fingerprint(self, *, plan_cwd: str | None = None, upstream_fingerprint: str = "") -> str:
        """Compute a deterministic content + dependency fingerprint for safe checkpoint resume."""
        effective_cwd = self.verify_cwd or plan_cwd or ""
        if effective_cwd:
            try:
                effective_cwd = str(Path(effective_cwd).expanduser().resolve())
            except OSError:
                effective_cwd = str(effective_cwd).strip()
        payload = {
            "id": self.id,
            "prompt": self.prompt,
            "verify_cmd": self.verify_cmd or "",
            "verify_cwd": effective_cwd,
            "require_reply_contains": list(self.require_reply_contains),
            "upstream": upstream_fingerprint,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass
class RelayPlan:
    """Ordered multi-step plan executed across a single live Codex session."""

    name: str
    steps: list[PlanStep]
    description: str = ""
    cwd: str | None = None
    thread_id: str | None = None
    window_title_hint: str | None = None
    max_consecutive_failures: int = 2
    night_mode: NightModeConfig = field(default_factory=NightModeConfig)
    notifications: NotificationConfig = field(
        default_factory=lambda: NotificationConfig.from_dict(None, use_env=True)
    )
    source_path: Path | None = None

    def step_fingerprints(self) -> dict[str, str]:
        """Compute ordered chained fingerprints so upstream edits invalidate downstream steps."""
        fps: dict[str, str] = {}
        prev = ""
        for step in self.steps:
            fp = step.fingerprint(plan_cwd=self.cwd, upstream_fingerprint=prev)
            fps[step.id] = fp
            prev = fp
        return fps


def load_plan(path: str | Path) -> RelayPlan:
    """Load and strictly validate a YAML or JSON relay plan."""
    plan_path = Path(path).expanduser().resolve()
    if not plan_path.is_file():
        raise FileNotFoundError(f"Plan file not found: {plan_path}")
    raw_text = plan_path.read_text(encoding="utf-8")
    if plan_path.suffix.lower() == ".json":
        data = json.loads(raw_text)
    else:
        data = yaml.safe_load(raw_text)
    if not isinstance(data, dict):
        raise ValueError("Plan root must be a YAML/JSON mapping.")
    return parse_plan_dict(data, source_path=plan_path)


def parse_plan_dict(data: dict[str, Any], *, source_path: Path | None = None) -> RelayPlan:
    name = str(data.get("name") or (source_path.stem if source_path else "unnamed-plan")).strip()
    if not name:
        raise ValueError("Plan 'name' must be non-empty.")

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("Plan must define a non-empty 'steps' list.")

    plan_cwd = data.get("cwd")
    if plan_cwd is not None and not isinstance(plan_cwd, str):
        raise ValueError("Plan 'cwd' must be a string path.")

    steps: list[PlanStep] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Step #{idx} must be a mapping.")
        step_id = str(item.get("id") or f"step-{idx:02d}").strip()
        if not step_id or step_id in seen_ids:
            raise ValueError(f"Step #{idx} has missing or duplicate id '{step_id}'.")
        seen_ids.add(step_id)

        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"Step '{step_id}' requires a non-empty 'prompt' string.")

        verify_cmd = item.get("verify_cmd")
        if verify_cmd is not None and (not isinstance(verify_cmd, str) or not verify_cmd.strip()):
            raise ValueError(f"Step '{step_id}' verify_cmd must be a non-empty string if set.")

        max_retries = int(item.get("max_retries", 2))
        if max_retries < 0:
            raise ValueError(f"Step '{step_id}' max_retries must be >= 0.")

        timeout_sec = float(item.get("timeout_sec", data.get("default_timeout_sec", 1800.0)))
        if timeout_sec <= 0:
            raise ValueError(f"Step '{step_id}' timeout_sec must be > 0.")

        req_contains = item.get("require_reply_contains") or []
        if isinstance(req_contains, str):
            req_contains = [req_contains]
        if not isinstance(req_contains, list) or not all(isinstance(x, str) for x in req_contains):
            raise ValueError(f"Step '{step_id}' require_reply_contains must be a list of strings.")

        steps.append(
            PlanStep(
                id=step_id,
                title=str(item.get("title") or "").strip(),
                prompt=prompt.strip(),
                verify_cmd=verify_cmd.strip() if isinstance(verify_cmd, str) else None,
                verify_cwd=str(item.get("verify_cwd") or plan_cwd)
                if (item.get("verify_cwd") or plan_cwd)
                else None,
                verify_timeout_sec=float(item.get("verify_timeout_sec", 300.0)),
                max_retries=max_retries,
                timeout_sec=timeout_sec,
                start_ack_timeout_sec=float(
                    item.get("start_ack_timeout_sec", data.get("start_ack_timeout_sec", 45.0))
                ),
                stop_on_fail=bool(item.get("stop_on_fail", True)),
                retry_prompt_template=str(item.get("retry_prompt_template") or DEFAULT_RETRY_TEMPLATE),
                require_reply_contains=list(req_contains),
            )
        )

    raw_night = data.get("night_mode")
    if raw_night is not None and not isinstance(raw_night, dict):
        raise ValueError("Plan 'night_mode' must be a mapping if set.")
    night_mode_cfg = NightModeConfig.from_dict(raw_night) if isinstance(raw_night, dict) else NightModeConfig()

    raw_notify = data.get("notifications")
    if raw_notify is not None and not isinstance(raw_notify, dict):
        raise ValueError("Plan 'notifications' must be a mapping if set.")
    notify_cfg = NotificationConfig.from_dict(raw_notify, use_env=True)

    return RelayPlan(
        name=name,
        description=str(data.get("description") or "").strip(),
        cwd=plan_cwd,
        thread_id=str(data["thread_id"]).strip() if data.get("thread_id") else None,
        window_title_hint=str(data["window_title_hint"]).strip()
        if data.get("window_title_hint")
        else None,
        max_consecutive_failures=max(1, int(data.get("max_consecutive_failures", 2))),
        night_mode=night_mode_cfg,
        notifications=notify_cfg,
        steps=steps,
        source_path=source_path,
    )
