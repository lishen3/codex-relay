"""Unit tests for RolloutWatcher JSONL event parsing and completion detection."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time

from codex_relay.watcher import RolloutWatcher, parse_rollout_events


def _append(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        fh.flush()


def test_parse_ignores_incomplete_trailing_line(tmp_path: Path) -> None:
    p = tmp_path / "rollout.jsonl"
    p.write_text('{"type":"session_meta","payload":{"id":"t1"}}\n{"type":"event_msg"', encoding="utf-8")
    events, offset = parse_rollout_events(p, 0)
    assert len(events) == 1
    assert offset == len('{"type":"session_meta","payload":{"id":"t1"}}\n'.encode("utf-8"))

    # Finish writing the trailing line and verify incremental read picks it up.
    with p.open("ab") as fh:
        fh.write(b',"payload":{"type":"task_started","turn_id":"u1"}}\n')
    events2, offset2 = parse_rollout_events(p, offset)
    assert len(events2) == 1
    assert events2[0]["payload"]["turn_id"] == "u1"
    assert offset2 > offset


def test_wait_detects_new_turn_and_ignores_historical_turns(tmp_path: Path) -> None:
    tid = "01a2b597-c3b7-7c61-8229-c28498ab726c"
    rollout = tmp_path / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T12-00-00-{tid}.jsonl"
    _append(rollout, {"type": "session_meta", "payload": {"id": tid, "cwd": "/work/demo"}})
    _append(rollout, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "old-turn"}})
    _append(
        rollout,
        {
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "old-turn", "last_agent_message": "old reply"},
        },
    )

    watcher = RolloutWatcher(tmp_path)
    baseline = watcher.snapshot_baseline(thread_id=tid)

    def _emit_new_turn() -> None:
        time.sleep(0.05)
        _append(rollout, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "new-turn"}})
        _append(rollout, {"type": "response_item", "payload": {"type": "function_call", "name": "shell"}})
        time.sleep(0.05)
        _append(
            rollout,
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "new-turn",
                    "duration_ms": 120,
                    "last_agent_message": "Fresh step done",
                },
            },
        )

    threading.Thread(target=_emit_new_turn, daemon=True).start()
    outcome = watcher.wait_for_turn_completion(
        baseline,
        thread_id=tid,
        timeout_sec=5.0,
        start_ack_timeout_sec=2.0,
        poll_interval_sec=0.02,
        post_complete_settle_sec=0.0,
    )
    assert outcome.status == "completed"
    assert outcome.turn_id == "new-turn"
    assert outcome.last_agent_message == "Fresh step done"
    assert outcome.tool_calls_count == 1
    assert outcome.duration_ms == 120


def test_wait_detects_brand_new_session_file_and_aborted_turn(tmp_path: Path) -> None:
    (tmp_path / "sessions").mkdir(parents=True)
    watcher = RolloutWatcher(tmp_path)
    baseline = watcher.snapshot_baseline()

    tid = "11111111-2222-3333-4444-555555555555"
    new_rollout = tmp_path / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T12-01-00-{tid}.jsonl"

    def _emit_abort() -> None:
        time.sleep(0.05)
        _append(new_rollout, {"type": "session_meta", "payload": {"id": tid, "cwd": "/work/new"}})
        _append(new_rollout, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-abort"}})
        time.sleep(0.04)
        _append(
            new_rollout,
            {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t-abort", "reason": "user_stop"}},
        )

    threading.Thread(target=_emit_abort, daemon=True).start()
    outcome = watcher.wait_for_turn_completion(
        baseline,
        timeout_sec=5.0,
        start_ack_timeout_sec=2.0,
        poll_interval_sec=0.02,
        post_complete_settle_sec=0.0,
    )
    assert outcome.status == "aborted"
    assert outcome.thread_id == tid
    assert outcome.abort_reason == "user_stop"


def test_start_ack_timeout_when_codex_never_starts(tmp_path: Path) -> None:
    (tmp_path / "sessions").mkdir(parents=True)
    watcher = RolloutWatcher(tmp_path)
    baseline = watcher.snapshot_baseline()
    outcome = watcher.wait_for_turn_completion(
        baseline,
        timeout_sec=5.0,
        start_ack_timeout_sec=0.12,
        poll_interval_sec=0.02,
    )
    assert outcome.status == "timeout"
    assert outcome.abort_reason and "start_ack_timeout" in outcome.abort_reason


def test_wait_resuming_older_non_latest_session_ignores_historical_complete(tmp_path: Path) -> None:
    """When resuming an older session without --thread-id, never replay its prior task_complete."""
    old_tid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    newer_tid = "ffffffff-1111-2222-3333-444444444444"
    old_rollout = tmp_path / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T10-00-00-{old_tid}.jsonl"
    newer_rollout = tmp_path / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T12-00-00-{newer_tid}.jsonl"

    _append(old_rollout, {"type": "session_meta", "payload": {"id": old_tid, "cwd": "/work/old"}})
    _append(old_rollout, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "hist-turn"}})
    _append(
        old_rollout,
        {
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "hist-turn", "last_agent_message": "stale reply"},
        },
    )
    time.sleep(0.02)
    _append(newer_rollout, {"type": "session_meta", "payload": {"id": newer_tid, "cwd": "/work/newer"}})

    watcher = RolloutWatcher(tmp_path)
    baseline = watcher.snapshot_baseline()
    assert baseline.rollout_path == newer_rollout
    assert baseline.known_rollout_sizes[str(old_rollout)] == old_rollout.stat().st_size

    def _resume_old_session() -> None:
        time.sleep(0.05)
        _append(old_rollout, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "resumed-turn"}})
        time.sleep(0.05)
        _append(
            old_rollout,
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "resumed-turn",
                    "last_agent_message": "resumed reply",
                },
            },
        )

    threading.Thread(target=_resume_old_session, daemon=True).start()
    outcome = watcher.wait_for_turn_completion(
        baseline,
        timeout_sec=5.0,
        start_ack_timeout_sec=2.0,
        poll_interval_sec=0.02,
        post_complete_settle_sec=0.0,
    )
    assert outcome.status == "completed"
    assert outcome.thread_id == old_tid
    assert outcome.turn_id == "resumed-turn"
    assert outcome.last_agent_message == "resumed reply"
