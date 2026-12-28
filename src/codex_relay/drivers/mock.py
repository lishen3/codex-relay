"""In-memory mock desktop driver for deterministic offline testing."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
from typing import Callable
import uuid

from codex_relay.drivers.base import DriverHealth, RelayDriver, UiState, WindowTarget


class MockDesktopDriver(RelayDriver):
    """Simulates visible Codex desktop dispatch by writing real rollout JSONL turn events."""

    name = "mock-desktop"

    def __init__(
        self,
        rollout_path: Path,
        *,
        thread_id: str | None = None,
        cwd: str | Path | None = None,
        responder: Callable[[str, int], tuple[str, str]] | None = None,
        rate_limits_provider: Callable[[str, int], dict | None] | None = None,
        ui_state_provider: Callable[[int], UiState] | None = None,
        delay_sec: float = 0.05,
    ) -> None:
        self.rollout_path = Path(rollout_path)
        self.thread_id = thread_id or str(uuid.uuid4())
        self.cwd = str(cwd) if cwd is not None else str(self.rollout_path.parent)
        self.responder = responder
        self.rate_limits_provider = rate_limits_provider
        self.ui_state_provider = ui_state_provider
        self.delay_sec = delay_sec
        self.sent_prompts: list[str] = []
        self._busy = False
        self._window = WindowTarget(
            pid=99999,
            window_id=123456,
            app_name="Chatgpt",
            title="ChatGPT (Mock)",
        )

    def health_check(self) -> DriverHealth:
        return DriverHealth(
            ok=True,
            driver_name=self.name,
            message="Mock desktop driver ready",
            window=self._window,
        )

    def find_window(self, *, title_hint: str | None = None) -> WindowTarget:
        return self._window

    def is_busy(self, *, title_hint: str | None = None) -> bool | None:
        return self._busy

    def inspect_ui_state(self, *, title_hint: str | None = None) -> UiState:
        if self.ui_state_provider is not None:
            return self.ui_state_provider(len(self.sent_prompts))
        return UiState(busy=self._busy)

    def send_prompt(self, prompt: str, *, title_hint: str | None = None) -> WindowTarget:
        idx = len(self.sent_prompts) + 1
        self.sent_prompts.append(prompt)
        self._busy = True

        def _simulate() -> None:
            turn_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            self.rollout_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.rollout_path.exists():
                self._append(
                    {
                        "timestamp": now,
                        "type": "session_meta",
                        "payload": {"id": self.thread_id, "cwd": self.cwd},
                    }
                )
            self._append(
                {
                    "timestamp": now,
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": prompt},
                }
            )
            self._append(
                {
                    "timestamp": now,
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": turn_id, "started_at": now},
                }
            )
            time.sleep(self.delay_sec)
            status = "completed"
            reply = f"Completed turn {idx}: {prompt[:60]}"
            if self.responder is not None:
                status, reply = self.responder(prompt, idx)
            if self.rate_limits_provider is not None:
                rl = self.rate_limits_provider(prompt, idx)
                if rl is not None:
                    self._append(
                        {
                            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                            "type": "event_msg",
                            "payload": {"type": "token_count", "rate_limits": rl},
                        }
                    )
            done_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            if status == "aborted":
                self._append(
                    {
                        "timestamp": done_ts,
                        "type": "event_msg",
                        "payload": {"type": "turn_aborted", "turn_id": turn_id, "reason": reply},
                    }
                )
            elif status == "completed":
                self._append(
                    {
                        "timestamp": done_ts,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": turn_id,
                            "duration_ms": int(self.delay_sec * 1000),
                            "last_agent_message": reply,
                            "completed_at": done_ts,
                        },
                    }
                )
            self._busy = False

        threading.Thread(target=_simulate, daemon=True).start()
        return self._window

    def _append(self, obj: dict) -> None:
        with self.rollout_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
            fh.flush()
