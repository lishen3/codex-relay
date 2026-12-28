"""Read-only watcher for Codex rollout JSONL logs and turn completion events."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable

from codex_relay.drivers.base import UiState
from codex_relay.recovery import QuotaSnapshot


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
    known_rollout_offsets: dict[str, int] = field(default_factory=dict)
    known_started_turn_ids_by_path: dict[str, frozenset[str]] = field(default_factory=dict)
    known_completed_turn_ids_by_path: dict[str, frozenset[str]] = field(default_factory=dict)


@dataclass
class TurnOutcome:
    """Structured outcome parsed from Codex rollout JSONL turn lifecycle events."""

    status: str  # "completed" | "aborted" | "timeout" | "ambiguous" | "approval_required" | "quota_exhausted"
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
    quota_snapshot: QuotaSnapshot | None = None
    ui_quota_hint: str = ""
    raw_event: dict[str, Any] = field(default_factory=dict)


@dataclass
class _CandidateTracker:
    """Per-rollout incremental event state tracked during wait_for_turn_completion."""

    path: Path
    offset: int
    seen_started_turn_ids: frozenset[str]
    seen_completed_turn_ids: frozenset[str]
    thread_id: str | None = None
    cwd: str | None = None
    active_turn_id: str | None = None
    started_at: str | None = None
    matched_prompt: bool | None = None  # None=unseen, True=matched, False=explicitly mismatched
    tool_calls: int = 0
    events_observed: int = 0
    last_assistant_text: str = ""
    last_quota: QuotaSnapshot | None = None
    terminal_status: str | None = None  # "completed" | "aborted"
    terminal_event: dict[str, Any] = field(default_factory=dict)
    terminal_payload: dict[str, Any] = field(default_factory=dict)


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

    def read_latest_quota(
        self,
        *,
        thread_id: str | None = None,
        scan_limit: int = 10,
    ) -> QuotaSnapshot | None:
        """Read the latest native rate_limits snapshot from local Codex rollout logs (read-only)."""
        if not self.sessions_dir.is_dir():
            return None
        if thread_id:
            found = self.find_rollout_for_thread(thread_id)
            paths = [found] if found is not None else []
        else:
            paths = sorted(
                self.sessions_dir.rglob("rollout-*.jsonl"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                reverse=True,
            )[: max(1, scan_limit)]

        for path in paths:
            snap = _extract_latest_quota_from_file(path)
            if snap is not None:
                return snap
        return None

    def snapshot_baseline(self, thread_id: str | None = None) -> RolloutBaseline:
        """Capture current rollout file offsets and existing turn IDs before sending a prompt."""
        known_mtimes: dict[str, float] = {}
        known_sizes: dict[str, int] = {}
        known_offsets: dict[str, int] = {}
        started_by_path: dict[str, frozenset[str]] = {}
        completed_by_path: dict[str, frozenset[str]] = {}
        all_paths: list[tuple[float, Path]] = []

        if self.sessions_dir.is_dir():
            for path in self.sessions_dir.rglob("rollout-*.jsonl"):
                try:
                    st = path.stat()
                    key = str(path)
                    known_mtimes[key] = st.st_mtime
                    known_sizes[key] = st.st_size
                    known_offsets[key] = st.st_size
                    all_paths.append((st.st_mtime, path))
                except OSError:
                    continue

        target_path = self.find_rollout_for_thread(thread_id) if thread_id else None
        if target_path is None and not thread_id and known_mtimes:
            # Record most recent rollout only as reference; active target will be detected by new events.
            latest_str = max(known_mtimes, key=known_mtimes.get)  # type: ignore[arg-type]
            target_path = Path(latest_str)

        # Scan turn history for the target rollout (and recent rollouts when unbound) so
        # stale in-flight turns from any session can never be mistaken for the newly dispatched turn.
        paths_to_scan: list[Path] = []
        if target_path is not None and target_path.is_file():
            paths_to_scan.append(target_path)
        if not thread_id:
            all_paths.sort(key=lambda item: item[0], reverse=True)
            for _, p in all_paths[:50]:
                if p not in paths_to_scan and p.is_file():
                    paths_to_scan.append(p)

        for scan_path in paths_to_scan:
            events, parsed_offset = parse_rollout_events(scan_path, 0)
            s_ids: set[str] = set()
            c_ids: set[str] = set()
            for ev in events:
                if ev.get("type") != "event_msg":
                    continue
                payload = ev.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                sub = payload.get("type")
                turn_id = payload.get("turn_id")
                if sub == "task_started" and isinstance(turn_id, str):
                    s_ids.add(turn_id)
                elif sub in ("task_complete", "turn_aborted") and isinstance(turn_id, str):
                    c_ids.add(turn_id)
            key = str(scan_path)
            known_offsets[key] = parsed_offset
            started_by_path[key] = frozenset(s_ids)
            completed_by_path[key] = frozenset(c_ids)

        target_key = str(target_path) if target_path is not None else ""
        started_ids = started_by_path.get(target_key, frozenset())
        completed_ids = completed_by_path.get(target_key, frozenset())
        offset = known_offsets.get(target_key, 0) if target_path is not None else 0
        resolved_tid = thread_id or (extract_thread_id_from_path(target_path) if target_path is not None else None)

        return RolloutBaseline(
            rollout_path=target_path,
            thread_id=resolved_tid,
            file_offset=offset,
            seen_started_turn_ids=started_ids,
            seen_completed_turn_ids=completed_ids,
            known_rollout_mtimes=known_mtimes,
            captured_at=time.monotonic(),
            known_rollout_sizes=known_sizes,
            known_rollout_offsets=known_offsets,
            known_started_turn_ids_by_path=started_by_path,
            known_completed_turn_ids_by_path=completed_by_path,
        )

    def _discover_candidate_rollouts(
        self,
        baseline: RolloutBaseline,
        explicit_thread_id: str | None,
    ) -> list[Path]:
        if explicit_thread_id:
            found = self.find_rollout_for_thread(explicit_thread_id)
            return [found] if found is not None else []

        if not self.sessions_dir.is_dir():
            return [baseline.rollout_path] if baseline.rollout_path and baseline.rollout_path.is_file() else []

        candidates: list[Path] = []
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
            prev_offset = baseline.known_rollout_offsets.get(key, prev_size or 0)
            if prev_mtime is None:
                candidates.append(path)
            elif size > prev_offset or mtime > prev_mtime + 1e-6 or (prev_size is not None and size > prev_size):
                candidates.append(path)
        return candidates

    def _make_tracker(self, path: Path, baseline: RolloutBaseline) -> _CandidateTracker:
        key = str(path)
        if key in baseline.known_rollout_offsets:
            start_offset = baseline.known_rollout_offsets[key]
        elif baseline.rollout_path and path == baseline.rollout_path:
            start_offset = baseline.file_offset
        elif key in baseline.known_rollout_sizes:
            start_offset = baseline.known_rollout_sizes[key]
        else:
            start_offset = 0

        if key in baseline.known_started_turn_ids_by_path:
            seen_started = baseline.known_started_turn_ids_by_path[key]
        elif baseline.rollout_path and path == baseline.rollout_path:
            seen_started = baseline.seen_started_turn_ids
        else:
            seen_started = frozenset()

        if key in baseline.known_completed_turn_ids_by_path:
            seen_completed = baseline.known_completed_turn_ids_by_path[key]
        elif baseline.rollout_path and path == baseline.rollout_path:
            seen_completed = baseline.seen_completed_turn_ids
        else:
            seen_completed = frozenset()

        meta_tid, meta_cwd = self._read_session_meta(path)
        return _CandidateTracker(
            path=path,
            offset=start_offset,
            seen_started_turn_ids=seen_started,
            seen_completed_turn_ids=seen_completed,
            thread_id=extract_thread_id_from_path(path) or meta_tid,
            cwd=meta_cwd,
        )

    def _consume_tracker_events(
        self,
        tracker: _CandidateTracker,
        *,
        norm_prompt_hint: str,
        on_event: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        if not tracker.path.is_file():
            return
        events, next_offset = parse_rollout_events(tracker.path, tracker.offset)
        tracker.offset = next_offset
        for ev in events:
            tracker.events_observed += 1
            if on_event is not None:
                on_event(ev)

            ev_type = ev.get("type")
            payload = ev.get("payload")
            if not isinstance(payload, dict):
                continue

            if ev_type == "session_meta":
                meta_id = payload.get("id")
                meta_cwd = payload.get("cwd")
                if isinstance(meta_id, str) and meta_id and not tracker.thread_id:
                    tracker.thread_id = meta_id
                if isinstance(meta_cwd, str) and meta_cwd and not tracker.cwd:
                    tracker.cwd = meta_cwd
                continue

            if ev_type == "response_item":
                sub = payload.get("type")
                if sub in ("custom_tool_call", "function_call"):
                    if tracker.active_turn_id is not None:
                        tracker.tool_calls += 1
                elif sub == "message":
                    role = payload.get("role")
                    text = _extract_message_text(payload)
                    if role == "assistant" and text and tracker.active_turn_id is not None:
                        tracker.last_assistant_text = text
                    elif role == "user" and text and norm_prompt_hint:
                        _update_prompt_match(tracker, text, norm_prompt_hint)
                continue

            if ev_type != "event_msg":
                continue

            sub = payload.get("type")
            if sub == "token_count":
                snap = QuotaSnapshot.from_rate_limits_payload(
                    payload.get("rate_limits"),
                    captured_at=str(ev.get("timestamp") or "") or None,
                )
                if snap is not None:
                    tracker.last_quota = snap
                continue

            if sub == "user_message" and norm_prompt_hint:
                msg_text = payload.get("message") or payload.get("text")
                if isinstance(msg_text, str) and msg_text.strip():
                    _update_prompt_match(tracker, msg_text, norm_prompt_hint)
                continue

            ev_turn = payload.get("turn_id")
            if sub == "task_started" and isinstance(ev_turn, str):
                if ev_turn not in tracker.seen_started_turn_ids and tracker.active_turn_id is None:
                    tracker.active_turn_id = ev_turn
                    tracker.started_at = str(ev.get("timestamp") or payload.get("started_at") or "")
            elif sub in ("task_complete", "turn_aborted"):
                # Strict turn binding: NEVER accept completion/abort unless we observed a new
                # task_started for this turn and the turn_id matches the active turn.
                if tracker.active_turn_id is None:
                    continue
                if isinstance(ev_turn, str) and ev_turn != tracker.active_turn_id:
                    continue
                if tracker.terminal_status is None:
                    tracker.terminal_status = "completed" if sub == "task_complete" else "aborted"
                    tracker.terminal_event = ev
                    tracker.terminal_payload = payload

    def _select_eligible_trackers(
        self,
        trackers: dict[str, _CandidateTracker],
        *,
        explicit_thread_id: str | None,
        cwd_hint: str | None,
        norm_prompt_hint: str,
        strict_cwd: bool,
    ) -> list[_CandidateTracker]:
        started = [t for t in trackers.values() if t.active_turn_id is not None]
        if not started:
            return []
        if explicit_thread_id:
            return started

        # 1. Prompt fingerprint filtering when available.
        if norm_prompt_hint:
            prompt_matched = [t for t in started if t.matched_prompt is True]
            if prompt_matched:
                started = prompt_matched
            else:
                started = [t for t in started if t.matched_prompt is not False]
                if not started:
                    return []

        # 2. Working directory filtering when cwd_hint is provided.
        if cwd_hint:
            # Refresh cwd lazily from sqlite/meta if still unknown.
            missing_cwd = [t for t in started if not t.cwd]
            if missing_cwd:
                db_info = self._read_sqlite_titles()
                for t in missing_cwd:
                    _, meta_cwd = self._read_session_meta(t.path)
                    t.cwd = meta_cwd or (db_info.get(t.thread_id or "", (None, None))[0])

            cwd_matched = [t for t in started if _cwd_matches(t.cwd, cwd_hint)]
            if cwd_matched:
                return cwd_matched
            if strict_cwd:
                return [t for t in started if t.cwd is None]
            # Even when strict_cwd=False, never hijack an unrelated project's session
            # unless its user prompt explicitly matched our dispatched prompt.
            return [t for t in started if t.cwd is None or t.matched_prompt is True]

        return started

    def wait_for_turn_completion(
        self,
        baseline: RolloutBaseline,
        *,
        thread_id: str | None = None,
        cwd_hint: str | None = None,
        prompt_hint: str | None = None,
        strict_cwd: bool = False,
        timeout_sec: float = 1800.0,
        start_ack_timeout_sec: float = 45.0,
        poll_interval_sec: float = 1.0,
        post_complete_settle_sec: float = 1.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        ui_busy_check: Callable[[], bool | None] | None = None,
        ui_state_check: Callable[[], UiState | None] | None = None,
        ui_poll_interval_sec: float = 5.0,
        pause_on_approval: bool = False,
    ) -> TurnOutcome:
        """Block until Codex emits task_complete or turn_aborted for the newly dispatched turn."""
        t0 = time.monotonic()
        norm_prompt_hint = _normalize_prompt_snippet(prompt_hint)
        trackers: dict[str, _CandidateTracker] = {}
        locked_key: str | None = None
        last_ui_poll = 0.0
        approval_hits = 0
        quota_ui_hits = 0

        while True:
            elapsed = time.monotonic() - t0
            locked = trackers.get(locked_key) if locked_key else None
            if elapsed >= timeout_sec:
                return TurnOutcome(
                    status="timeout",
                    thread_id=(locked.thread_id if locked else thread_id),
                    rollout_path=(locked.path if locked else None),
                    turn_id=(locked.active_turn_id if locked else None),
                    started_at=(locked.started_at if locked else None),
                    last_agent_message=(locked.last_assistant_text if locked else ""),
                    tool_calls_count=(locked.tool_calls if locked else 0),
                    events_observed=(locked.events_observed if locked else 0),
                    elapsed_wall_sec=elapsed,
                    quota_snapshot=(locked.last_quota if locked else None),
                )

            for cand_path in self._discover_candidate_rollouts(baseline, thread_id):
                key = str(cand_path)
                if key not in trackers:
                    trackers[key] = self._make_tracker(cand_path, baseline)

            for tracker in trackers.values():
                self._consume_tracker_events(
                    tracker,
                    norm_prompt_hint=norm_prompt_hint,
                    on_event=on_event,
                )

            eligible = self._select_eligible_trackers(
                trackers,
                explicit_thread_id=thread_id,
                cwd_hint=cwd_hint,
                norm_prompt_hint=norm_prompt_hint,
                strict_cwd=strict_cwd,
            )

            if not thread_id and len(eligible) > 1:
                conflict_ids = ", ".join(
                    f"{t.thread_id or t.path.name}(turn={t.active_turn_id})" for t in eligible
                )
                return TurnOutcome(
                    status="ambiguous",
                    thread_id=None,
                    rollout_path=None,
                    turn_id=None,
                    abort_reason=(
                        f"ambiguous_session: multiple Codex sessions started new turns concurrently "
                        f"({conflict_ids}); specify thread_id or cwd to bind unambiguously"
                    ),
                    events_observed=sum(t.events_observed for t in eligible),
                    elapsed_wall_sec=time.monotonic() - t0,
                )

            if len(eligible) == 1:
                chosen = eligible[0]
                locked_key = str(chosen.path)
                if chosen.terminal_status == "completed":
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
                    payload = chosen.terminal_payload
                    ev = chosen.terminal_event
                    ev_turn = payload.get("turn_id")
                    msg = payload.get("last_agent_message")
                    final_msg = msg if isinstance(msg, str) and msg.strip() else chosen.last_assistant_text
                    return TurnOutcome(
                        status="completed",
                        thread_id=chosen.thread_id or thread_id,
                        rollout_path=chosen.path,
                        turn_id=ev_turn if isinstance(ev_turn, str) else chosen.active_turn_id,
                        started_at=chosen.started_at or str(payload.get("started_at") or ""),
                        completed_at=str(ev.get("timestamp") or payload.get("completed_at") or ""),
                        duration_ms=payload.get("duration_ms")
                        if isinstance(payload.get("duration_ms"), int)
                        else None,
                        last_agent_message=final_msg,
                        tool_calls_count=chosen.tool_calls,
                        events_observed=chosen.events_observed,
                        elapsed_wall_sec=time.monotonic() - t0,
                        quota_snapshot=chosen.last_quota,
                        raw_event=ev,
                    )
                if chosen.terminal_status == "aborted":
                    payload = chosen.terminal_payload
                    ev = chosen.terminal_event
                    ev_turn = payload.get("turn_id")
                    return TurnOutcome(
                        status="aborted",
                        thread_id=chosen.thread_id or thread_id,
                        rollout_path=chosen.path,
                        turn_id=ev_turn if isinstance(ev_turn, str) else chosen.active_turn_id,
                        started_at=chosen.started_at,
                        completed_at=str(ev.get("timestamp") or ""),
                        last_agent_message=chosen.last_assistant_text,
                        abort_reason=str(payload.get("reason") or "aborted"),
                        tool_calls_count=chosen.tool_calls,
                        events_observed=chosen.events_observed,
                        elapsed_wall_sec=time.monotonic() - t0,
                        quota_snapshot=chosen.last_quota,
                        raw_event=ev,
                    )

            # Periodic live UI inspection for approval prompts and quota banners.
            now_mono = time.monotonic()
            if ui_state_check is not None and (now_mono - last_ui_poll) >= max(0.05, ui_poll_interval_sec):
                last_ui_poll = now_mono
                ui = ui_state_check()
                if ui is not None:
                    cur = trackers.get(locked_key) if locked_key else None
                    if pause_on_approval and ui.approval_pending:
                        approval_hits += 1
                        if approval_hits >= 2:
                            return TurnOutcome(
                                status="approval_required",
                                thread_id=(cur.thread_id if cur else thread_id),
                                rollout_path=(cur.path if cur else None),
                                turn_id=(cur.active_turn_id if cur else None),
                                started_at=(cur.started_at if cur else None),
                                last_agent_message=(cur.last_assistant_text if cur else ""),
                                abort_reason=(
                                    f"approval_required: {ui.approval_excerpt or 'Manual approval prompt visible in Codex Desktop'}"
                                ),
                                tool_calls_count=(cur.tool_calls if cur else 0),
                                events_observed=(cur.events_observed if cur else 0),
                                elapsed_wall_sec=time.monotonic() - t0,
                                quota_snapshot=(cur.last_quota if cur else None),
                            )
                    else:
                        approval_hits = 0

                    if ui.quota_limited and ui.busy is not True:
                        quota_ui_hits += 1
                        if quota_ui_hits >= 2:
                            snap = (cur.last_quota if cur else None) or self.read_latest_quota(
                                thread_id=(cur.thread_id if cur else thread_id)
                            )
                            return TurnOutcome(
                                status="quota_exhausted",
                                thread_id=(cur.thread_id if cur else thread_id),
                                rollout_path=(cur.path if cur else None),
                                turn_id=(cur.active_turn_id if cur else None),
                                started_at=(cur.started_at if cur else None),
                                last_agent_message=(cur.last_assistant_text if cur else ""),
                                abort_reason=ui.quota_hint_text or "Codex Desktop reported usage/rate limit reached",
                                tool_calls_count=(cur.tool_calls if cur else 0),
                                events_observed=(cur.events_observed if cur else 0),
                                elapsed_wall_sec=time.monotonic() - t0,
                                quota_snapshot=snap,
                                ui_quota_hint=ui.quota_hint_text,
                            )
                    else:
                        quota_ui_hits = 0

            if locked_key is None and elapsed >= start_ack_timeout_sec:
                latest_q = self.read_latest_quota(thread_id=thread_id)
                return TurnOutcome(
                    status="timeout",
                    thread_id=thread_id,
                    rollout_path=None,
                    turn_id=None,
                    abort_reason="start_ack_timeout: no new task_started observed in Codex rollout logs",
                    events_observed=sum(t.events_observed for t in trackers.values()),
                    elapsed_wall_sec=elapsed,
                    quota_snapshot=latest_q,
                )

            time.sleep(poll_interval_sec)


def _normalize_cwd(path_str: str | None) -> str | None:
    if not path_str:
        return None
    try:
        resolved = str(Path(path_str).expanduser().resolve())
    except OSError:
        resolved = str(path_str).strip()
    return resolved.lower() if Path.cwd().drive else resolved


def _cwd_matches(session_cwd: str | None, hint_cwd: str | None) -> bool:
    norm_s = _normalize_cwd(session_cwd)
    norm_h = _normalize_cwd(hint_cwd)
    if not norm_s or not norm_h:
        return False
    if norm_s == norm_h:
        return True
    try:
        ps = Path(norm_s)
        ph = Path(norm_h)
        return ps.is_relative_to(ph) or ph.is_relative_to(ps)
    except ValueError:
        return False


def _normalize_prompt_snippet(text: str | None, limit: int = 120) -> str:
    if not text:
        return ""
    collapsed = " ".join(text.split()).strip()
    return collapsed[:limit]


def _update_prompt_match(tracker: _CandidateTracker, observed_text: str, norm_prompt_hint: str) -> None:
    obs = _normalize_prompt_snippet(observed_text, limit=max(len(norm_prompt_hint) + 40, 200))
    if not obs:
        return
    if norm_prompt_hint in obs or obs in norm_prompt_hint:
        tracker.matched_prompt = True
    elif tracker.matched_prompt is not True:
        tracker.matched_prompt = False


def _extract_latest_quota_from_file(path: Path, *, max_tail_bytes: int = 512_000) -> QuotaSnapshot | None:
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        start = max(0, size - max_tail_bytes)
        with path.open("rb") as fh:
            fh.seek(start)
            if start > 0:
                fh.readline()  # discard partial first line
            lines = fh.readlines()
    except OSError:
        return None
    for raw_line in reversed(lines):
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text or "token_count" not in text:
            continue
        try:
            ev = json.loads(text)
        except ValueError:
            continue
        if ev.get("type") != "event_msg":
            continue
        payload = ev.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        snap = QuotaSnapshot.from_rate_limits_payload(
            payload.get("rate_limits"),
            captured_at=str(ev.get("timestamp") or "") or None,
        )
        if snap is not None:
            return snap
    return None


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
