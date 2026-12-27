"""Read-only watcher for Codex rollout JSONL logs and turn completion events."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable


ROLLOUT_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$"
)


@dataclass(frozen=True)
class SessionInfo:
    """Metadata describing a local Codex session rollout file."""

    thread_id: str
    rollout_path: Path
    cwd: str | None = None
    title: str | None = None
    updated_at: float = 0.0
    size_bytes: int = 0


@dataclass(frozen=True)
class RolloutBaseline:
    """Snapshot taken right before dispatching a prompt to detect the new turn."""

    rollout_path: Path | None
    thread_id: str | None
    file_offset: int
    seen_started_turn_ids: frozenset[str]
    seen_completed_turn_ids: frozenset[str]
    known_rollout_mtimes: dict[str, float]
    captured_at: float
    known_rollout_sizes: dict[str, int] = field(default_factory=dict)


@dataclass
class TurnOutcome:
    """Structured outcome parsed from Codex rollout JSONL turn lifecycle events."""

    status: str  # "completed" | "aborted" | "timeout"
    thread_id: str | None = None
    rollout_path: Path | None = None
    turn_id: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    duration_ms: int | None = None
    last_agent_message: str = ""
    abort_reason: str | None = None
    tool_calls_count: int = 0
    events_observed: int = 0
    elapsed_wall_sec: float = 0.0
    raw_event: dict[str, Any] = field(default_factory=dict)


def extract_thread_id_from_path(path: Path) -> str | None:
    match = ROLLOUT_ID_RE.search(path.name)
    return match.group(1) if match else None


def parse_rollout_events(path: Path, start_offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Read complete JSONL records starting at byte offset; ignore incomplete trailing lines."""
    if not path.is_file():
        return [], start_offset
    events: list[dict[str, Any]] = []
    offset = start_offset
    with path.open("rb") as fh:
        fh.seek(start_offset)
        while True:
            line = fh.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                # Incomplete trailing write; wait for next poll cycle.
                break
            offset = fh.tell()
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if isinstance(obj, dict):
                events.append(obj)
    return events, offset


class RolloutWatcher:
    """Monitors ~/.codex/sessions rollout JSONL files to accurately detect turn completion."""

    def __init__(self, codex_home: Path) -> None:
        self.codex_home = Path(codex_home).expanduser()
        self.sessions_dir = self.codex_home / "sessions"
        self.state_db = self.codex_home / "state_5.sqlite"

    def _read_sqlite_titles(self) -> dict[str, tuple[str | None, str | None]]:
        if not self.state_db.is_file():
            return {}
        info: dict[str, tuple[str | None, str | None]] = {}
        try:
            con = sqlite3.connect(f"file:{self.state_db}?mode=ro", uri=True)
            try:
                con.execute("PRAGMA query_only=ON")
                rows = con.execute("SELECT id, cwd, title FROM threads").fetchall()
                for tid, cwd, title in rows:
                    if isinstance(tid, str):
                        info[tid] = (
                            cwd if isinstance(cwd, str) else None,
                            title if isinstance(title, str) else None,
                        )
            finally:
                con.close()
        except sqlite3.Error:
            return {}
        return info

    def _read_session_meta(self, path: Path) -> tuple[str | None, str | None]:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for _ in range(5):
                    line = fh.readline()
                    if not line:
                        break
                    obj = json.loads(line)
                    if obj.get("type") == "session_meta":
                        payload = obj.get("payload") or {}
                        if isinstance(payload, dict):
                            return payload.get("id"), payload.get("cwd")
        except (OSError, ValueError):
            pass
        return extract_thread_id_from_path(path), None

    def list_sessions(self, *, limit: int = 20, cwd_filter: str | None = None) -> list[SessionInfo]:
        if not self.sessions_dir.is_dir():
            return []
        files = sorted(
            self.sessions_dir.rglob("rollout-*.jsonl"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        db_info = self._read_sqlite_titles()
        norm_filter = str(Path(cwd_filter).resolve()) if cwd_filter else None
        results: list[SessionInfo] = []
        for path in files:
            try:
                st = path.stat()
            except OSError:
                continue
            tid = extract_thread_id_from_path(path)
            cwd, title = db_info.get(tid or "", (None, None))
            if not tid or cwd is None:
                meta_tid, meta_cwd = self._read_session_meta(path)
                tid = tid or meta_tid or path.stem
                cwd = cwd or meta_cwd
            if norm_filter:
                if not cwd:
                    continue
                try:
                    if str(Path(cwd).resolve()) != norm_filter:
                        continue
                except OSError:
                    if cwd != cwd_filter:
                        continue
            results.append(
                SessionInfo(
                    thread_id=tid,
                    rollout_path=path,
                    cwd=cwd,
                    title=(title or "").splitlines()[0][:100] if title else None,
                    updated_at=st.st_mtime,
                    size_bytes=st.st_size,
                )
            )
            if len(results) >= limit:
                break
        return results

    def find_rollout_for_thread(self, thread_id: str) -> Path | None:
        if not self.sessions_dir.is_dir():
            return None
        matches = sorted(
            self.sessions_dir.rglob(f"*{thread_id}*.jsonl"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        return matches[0] if matches else None

    def snapshot_baseline(self, thread_id: str | None = None) -> RolloutBaseline:
        """Capture current rollout file offsets and existing turn IDs before sending a prompt."""
        known_mtimes: dict[str, float] = {}
        known_sizes: dict[str, int] = {}
        if self.sessions_dir.is_dir():
            for path in self.sessions_dir.rglob("rollout-*.jsonl"):
                try:
                    st = path.stat()
                    key = str(path)
                    known_mtimes[key] = st.st_mtime
                    known_sizes[key] = st.st_size
                except OSError:
                    continue

        target_path = self.find_rollout_for_thread(thread_id) if thread_id else None
        if target_path is None and not thread_id and known_mtimes:
            # Record most recent rollout only as reference; active target will be detected by new events.
            latest_str = max(known_mtimes, key=known_mtimes.get)  # type: ignore[arg-type]
            target_path = Path(latest_str)

        started_ids: set[str] = set()
        completed_ids: set[str] = set()
        offset = 0
        resolved_tid = thread_id
        if target_path is not None and target_path.is_file():
            events, offset = parse_rollout_events(target_path, 0)
            resolved_tid = resolved_tid or extract_thread_id_from_path(target_path)
            for ev in events:
                if ev.get("type") != "event_msg":
                    continue
                payload = ev.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                sub = payload.get("type")
                turn_id = payload.get("turn_id")
                if sub == "task_started" and isinstance(turn_id, str):
                    started_ids.add(turn_id)
                elif sub in ("task_complete", "turn_aborted") and isinstance(turn_id, str):
                    completed_ids.add(turn_id)

        return RolloutBaseline(
            rollout_path=target_path,
            thread_id=resolved_tid,
            file_offset=offset,
            seen_started_turn_ids=frozenset(started_ids),
            seen_completed_turn_ids=frozenset(completed_ids),
            known_rollout_mtimes=known_mtimes,
            captured_at=time.monotonic(),
            known_rollout_sizes=known_sizes,
        )

    def _detect_active_rollout(
        self,
        baseline: RolloutBaseline,
        explicit_thread_id: str | None,
    ) -> tuple[Path | None, int]:
        if explicit_thread_id:
            found = self.find_rollout_for_thread(explicit_thread_id)
            if found is not None:
                if baseline.rollout_path and found == baseline.rollout_path:
                    return found, baseline.file_offset
                return found, baseline.known_rollout_sizes.get(str(found), 0)
            return None, 0

        if not self.sessions_dir.is_dir():
            return baseline.rollout_path, baseline.file_offset

        # Check for a brand new rollout file created after baseline (e.g., new chat in Codex Desktop).
        newest_new: tuple[float, Path] | None = None
        newest_modified: tuple[float, Path] | None = None
        for path in self.sessions_dir.rglob("rollout-*.jsonl"):
            try:
                st = path.stat()
                mtime = st.st_mtime
                size = st.st_size
            except OSError:
                continue
            key = str(path)
            prev_mtime = baseline.known_rollout_mtimes.get(key)
            prev_size = baseline.known_rollout_sizes.get(key)
            if prev_mtime is None:
                if newest_new is None or mtime > newest_new[0]:
                    newest_new = (mtime, path)
            elif mtime > prev_mtime + 1e-6 or (prev_size is not None and size > prev_size):
                if newest_modified is None or mtime > newest_modified[0]:
                    newest_modified = (mtime, path)

        if newest_new is not None:
            return newest_new[1], 0
        if newest_modified is not None:
            path = newest_modified[1]
            if baseline.rollout_path and path == baseline.rollout_path:
                return path, baseline.file_offset
            return path, baseline.known_rollout_sizes.get(str(path), 0)
        return baseline.rollout_path, baseline.file_offset

    def wait_for_turn_completion(
        self,
        baseline: RolloutBaseline,
        *,
        thread_id: str | None = None,
        timeout_sec: float = 1800.0,
        start_ack_timeout_sec: float = 45.0,
        poll_interval_sec: float = 1.0,
        post_complete_settle_sec: float = 1.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        ui_busy_check: Callable[[], bool | None] | None = None,
    ) -> TurnOutcome:
        """Block until Codex emits task_complete or turn_aborted for the newly dispatched turn."""
        t0 = time.monotonic()
        active_path: Path | None = None
        offset = 0
        active_turn_id: str | None = None
        started_at: str | None = None
        tool_calls = 0
        events_observed = 0
        last_assistant_text = ""

        while True:
            elapsed = time.monotonic() - t0
            if elapsed >= timeout_sec:
                return TurnOutcome(
                    status="timeout",
                    thread_id=extract_thread_id_from_path(active_path) if active_path else thread_id,
                    rollout_path=active_path,
                    turn_id=active_turn_id,
                    started_at=started_at,
                    last_agent_message=last_assistant_text,
                    tool_calls_count=tool_calls,
                    events_observed=events_observed,
                    elapsed_wall_sec=elapsed,
                )

            if active_path is None:
                cand_path, cand_offset = self._detect_active_rollout(baseline, thread_id)
                if cand_path is not None:
                    # Only lock onto a candidate if it is new, explicitly targeted, or actually grew.
                    if (
                        thread_id
                        or str(cand_path) not in baseline.known_rollout_mtimes
                        or (cand_path.is_file() and cand_path.stat().st_size > cand_offset)
                    ):
                        active_path = cand_path
                        offset = cand_offset

            if active_path is not None and active_path.is_file():
                events, offset = parse_rollout_events(active_path, offset)
                for ev in events:
                    events_observed += 1
                    if on_event is not None:
                        on_event(ev)

                    ev_type = ev.get("type")
                    payload = ev.get("payload")
                    if not isinstance(payload, dict):
                        continue

                    if ev_type == "response_item":
                        sub = payload.get("type")
                        if sub in ("custom_tool_call", "function_call"):
                            tool_calls += 1
                        elif sub == "message" and payload.get("role") == "assistant":
                            text = _extract_message_text(payload)
                            if text:
                                last_assistant_text = text
                        continue

                    if ev_type != "event_msg":
                        continue

                    sub = payload.get("type")
                    ev_turn = payload.get("turn_id")
                    if sub == "task_started" and isinstance(ev_turn, str):
                        if ev_turn not in baseline.seen_started_turn_ids:
                            active_turn_id = ev_turn
                            started_at = str(ev.get("timestamp") or payload.get("started_at") or "")
                    elif sub == "task_complete":
                        is_new_turn = (
                            (active_turn_id is not None and ev_turn == active_turn_id)
                            or (
                                isinstance(ev_turn, str)
                                and ev_turn not in baseline.seen_completed_turn_ids
                            )
                            or (ev_turn is None and active_turn_id is not None)
                        )
                        if is_new_turn:
                            if post_complete_settle_sec > 0:
                                time.sleep(post_complete_settle_sec)
                            # Optional dual-signal confirmation via UI state when provided.
                            if ui_busy_check is not None:
                                settle_deadline = time.monotonic() + min(15.0, timeout_sec)
                                while time.monotonic() < settle_deadline:
                                    busy = ui_busy_check()
                                    if busy is not True:
                                        break
                                    time.sleep(min(0.5, poll_interval_sec))
                            msg = payload.get("last_agent_message")
                            final_msg = msg if isinstance(msg, str) and msg.strip() else last_assistant_text
                            return TurnOutcome(
                                status="completed",
                                thread_id=extract_thread_id_from_path(active_path) or thread_id,
                                rollout_path=active_path,
                                turn_id=ev_turn if isinstance(ev_turn, str) else active_turn_id,
                                started_at=started_at or str(payload.get("started_at") or ""),
                                completed_at=str(ev.get("timestamp") or payload.get("completed_at") or ""),
                                duration_ms=payload.get("duration_ms")
                                if isinstance(payload.get("duration_ms"), int)
                                else None,
                                last_agent_message=final_msg,
                                tool_calls_count=tool_calls,
                                events_observed=events_observed,
                                elapsed_wall_sec=time.monotonic() - t0,
                                raw_event=ev,
                            )
                    elif sub == "turn_aborted":
                        is_new_turn = (
                            (active_turn_id is not None and (ev_turn is None or ev_turn == active_turn_id))
                            or (
                                isinstance(ev_turn, str)
                                and ev_turn not in baseline.seen_completed_turn_ids
                            )
                        )
                        if is_new_turn:
                            return TurnOutcome(
                                status="aborted",
                                thread_id=extract_thread_id_from_path(active_path) or thread_id,
                                rollout_path=active_path,
                                turn_id=ev_turn if isinstance(ev_turn, str) else active_turn_id,
                                started_at=started_at,
                                completed_at=str(ev.get("timestamp") or ""),
                                last_agent_message=last_assistant_text,
                                abort_reason=str(payload.get("reason") or "aborted"),
                                tool_calls_count=tool_calls,
                                events_observed=events_observed,
                                elapsed_wall_sec=time.monotonic() - t0,
                                raw_event=ev,
                            )

            if active_turn_id is None and elapsed >= start_ack_timeout_sec:
                return TurnOutcome(
                    status="timeout",
                    thread_id=extract_thread_id_from_path(active_path) if active_path else thread_id,
                    rollout_path=active_path,
                    turn_id=None,
                    abort_reason="start_ack_timeout: no new task_started observed in Codex rollout logs",
                    events_observed=events_observed,
                    elapsed_wall_sec=elapsed,
                )

            time.sleep(poll_interval_sec)


def _extract_message_text(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt:
                    chunks.append(txt)
        return "\n".join(chunks).strip()
    return ""
