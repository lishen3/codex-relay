"""Abstract driver interface for visible desktop dispatch to Codex."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class DriverError(RuntimeError):
    """Raised when the desktop driver cannot locate or send to Codex."""


@dataclass(frozen=True)
class WindowTarget:
    """Identifies a live Codex / ChatGPT desktop window."""

    pid: int
    window_id: int
    app_name: str
    title: str
    bounds: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DriverHealth:
    """Diagnostic health status of the active driver."""

    ok: bool
    driver_name: str
    message: str
    window: WindowTarget | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class UiState:
    """Structured live UI state sampled from Codex Desktop."""

    busy: bool | None = None
    locked_reason: str | None = None
    approval_pending: bool = False
    approval_excerpt: str = ""
    quota_limited: bool = False
    quota_hint_text: str = ""


class RelayDriver(ABC):
    """Unified interface for sending prompts into a visible Codex desktop window."""

    name: str = "abstract"

    @abstractmethod
    def health_check(self) -> DriverHealth:
        """Verify driver availability and check if a target Codex window is visible."""

    @abstractmethod
    def find_window(self, *, title_hint: str | None = None) -> WindowTarget:
        """Locate the target Codex desktop window or raise DriverError."""

    @abstractmethod
    def send_prompt(self, prompt: str, *, title_hint: str | None = None) -> WindowTarget:
        """Deliver a prompt into the Codex input box and submit it visibly."""

    def is_busy(self, *, title_hint: str | None = None) -> bool | None:
        """Optional UI-level hint: True if Stop button is visible, False if idle, None if unknown."""
        return None

    def inspect_ui_state(self, *, title_hint: str | None = None) -> UiState:
        """Sample live UI state (busy, lock banner, approval prompt, quota banner)."""
        return UiState(busy=self.is_busy(title_hint=title_hint))

    def close(self) -> None:
        """Release any managed child process or handle."""

    def __enter__(self) -> "RelayDriver":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
