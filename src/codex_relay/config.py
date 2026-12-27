"""Configuration and safety guardrails for codex-relay."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path


def default_codex_home() -> Path:
    env = os.environ.get("CODEX_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    user_profile = os.environ.get("USERPROFILE", "").strip()
    if os.name == "nt" and user_profile:
        return Path(user_profile) / ".codex"
    return Path.home() / ".codex"


def default_platform_mode() -> str:
    env = os.environ.get("CODEX_RELAY_PLATFORM", "").strip().lower()
    return env if env in ("auto", "linux", "windows") else "auto"


@dataclass
class RelayConfig:
    """Runtime settings and safety limits for desktop relay orchestration."""

    codex_home: Path = field(default_factory=default_codex_home)
    cua_driver_bin: str = "cua-driver"
    platform_mode: str = field(default_factory=default_platform_mode)
    app_keywords: tuple[str, ...] = ("ChatGPT", "Codex")
    input_hints: tuple[str, ...] = (
        "和 Codex 一起工作",
        "Work with Codex",
        "Ask anything",
        "Message Codex",
        "Follow up",
        "Ask",
    )
    poll_interval_sec: float = 1.0
    start_ack_timeout_sec: float = 45.0
    default_step_timeout_sec: float = 1800.0
    post_complete_settle_sec: float = 1.5
    max_consecutive_failures: int = 2
    restore_clipboard: bool = True
    state_dir: Path | None = None

    @property
    def sessions_dir(self) -> Path:
        return self.codex_home / "sessions"

    @property
    def state_db_path(self) -> Path:
        return self.codex_home / "state_5.sqlite"

    def resolved_state_dir(self, base_dir: Path | None = None) -> Path:
        if self.state_dir is not None:
            return self.state_dir
        root = base_dir if base_dir is not None else Path.cwd()
        return root / ".codex-relay"
