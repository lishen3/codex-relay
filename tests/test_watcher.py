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
    p.write_bytes(b'{"type":"session_meta","payload":{"id":"t1"}}\n{"type":"event_msg"')
    events, offset = parse_rollout_events(p, 0)
    assert len(events) == 1
    assert offset == len(b'{"type":"session_meta","payload":{"id":"t1"}}\n')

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


def test_wait_ignores_stale_in_flight_turn_completion_in_same_session(tmp_path: Path) -> None:
    """An already in-flight older turn finishing after baseline must NOT complete the new turn."""
    tid = "12121212-3434-5656-7878-909090909090"
    rollout = tmp_path / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T10-00-00-{tid}.jsonl"
    _append(rollout, {"type": "session_meta", "payload": {"id": tid, "cwd": str(tmp_path / "app")}})
    # Old turn is STILL running when baseline is captured (started, not yet completed).
    _append(rollout, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "in-flight-old"}})

    watcher = RolloutWatcher(tmp_path)
    baseline = watcher.snapshot_baseline(thread_id=tid)

    def _emit_sequence() -> None:
        time.sleep(0.03)
        # Old turn finishes first!
        _append(
            rollout,
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "in-flight-old",
                    "last_agent_message": "stale old turn reply",
                },
            },
        )
        time.sleep(0.04)
        # New turn actually starts and finishes later.
        _append(rollout, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "brand-new-turn"}})
        time.sleep(0.04)
        _append(
            rollout,
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "brand-new-turn",
                    "last_agent_message": "actual new turn reply",
                },
            },
        )

    threading.Thread(target=_emit_sequence, daemon=True).start()
    outcome = watcher.wait_for_turn_completion(
        baseline,
        thread_id=tid,
        timeout_sec=5.0,
        start_ack_timeout_sec=2.0,
        poll_interval_sec=0.02,
        post_complete_settle_sec=0.0,
    )
    assert outcome.status == "completed"
    assert outcome.turn_id == "brand-new-turn"
    assert outcome.last_agent_message == "actual new turn reply"


def test_wait_ignores_other_session_finishing_and_tracks_target_session(tmp_path: Path) -> None:
    """When Session B finishes an older turn while Relay waits for Session A, ignore B and bind A."""
    tid_a = "aaaaaaaa-1111-2222-3333-444444444444"
    tid_b = "bbbbbbbb-1111-2222-3333-444444444444"
    dir_a = tmp_path / "frontend"
    dir_b = tmp_path / "backend"
    dir_a.mkdir()
    dir_b.mkdir()
    rollout_a = tmp_path / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T10-00-00-{tid_a}.jsonl"
    rollout_b = tmp_path / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T10-00-01-{tid_b}.jsonl"

    _append(rollout_a, {"type": "session_meta", "payload": {"id": tid_a, "cwd": str(dir_a)}})
    _append(rollout_b, {"type": "session_meta", "payload": {"id": tid_b, "cwd": str(dir_b)}})
    _append(rollout_b, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "b-old"}})

    watcher = RolloutWatcher(tmp_path)
    baseline = watcher.snapshot_baseline()

    def _emit_cross_session() -> None:
        time.sleep(0.03)
        # Session B completes its pre-existing task first.
        _append(
            rollout_b,
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "b-old", "last_agent_message": "B done"},
            },
        )
        time.sleep(0.04)
        # Session A starts and completes our dispatched turn.
        _append(rollout_a, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "a-new"}})
        time.sleep(0.04)
        _append(
            rollout_a,
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "a-new", "last_agent_message": "A done"},
            },
        )

    threading.Thread(target=_emit_cross_session, daemon=True).start()
    outcome = watcher.wait_for_turn_completion(
        baseline,
        cwd_hint=str(dir_a),
        timeout_sec=5.0,
        start_ack_timeout_sec=2.0,
        poll_interval_sec=0.02,
        post_complete_settle_sec=0.0,
    )
    assert outcome.status == "completed"
    assert outcome.thread_id == tid_a
    assert outcome.turn_id == "a-new"
    assert outcome.last_agent_message == "A done"


def test_wait_disambiguates_by_cwd_and_pauses_on_ambiguous_concurrent_starts(tmp_path: Path) -> None:
    """Concurrent new turns across two sessions disambiguate via cwd_hint or return ambiguous."""
    tid_a = "cccccccc-1111-2222-3333-444444444444"
    tid_b = "dddddddd-1111-2222-3333-444444444444"
    dir_a = tmp_path / "repo_a"
    dir_b = tmp_path / "repo_b"
    dir_a.mkdir()
    dir_b.mkdir()
    rollout_a = tmp_path / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T11-00-00-{tid_a}.jsonl"
    rollout_b = tmp_path / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T11-00-01-{tid_b}.jsonl"

    _append(rollout_a, {"type": "session_meta", "payload": {"id": tid_a, "cwd": str(dir_a)}})
    _append(rollout_b, {"type": "session_meta", "payload": {"id": tid_b, "cwd": str(dir_b)}})

    watcher = RolloutWatcher(tmp_path)
    baseline1 = watcher.snapshot_baseline()

    # Both sessions start new turns simultaneously, but cwd_hint picks repo_a cleanly.
    _append(rollout_a, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "a-1"}})
    _append(rollout_b, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "b-1"}})
    _append(
        rollout_b,
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "b-1", "last_agent_message": "B1"}},
    )
    _append(
        rollout_a,
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "a-1", "last_agent_message": "A1"}},
    )

    out1 = watcher.wait_for_turn_completion(
        baseline1,
        cwd_hint=str(dir_a),
        timeout_sec=3.0,
        start_ack_timeout_sec=1.0,
        poll_interval_sec=0.02,
        post_complete_settle_sec=0.0,
    )
    assert out1.status == "completed"
    assert out1.thread_id == tid_a
    assert out1.turn_id == "a-1"

    # Without thread_id, cwd_hint, or prompt_hint, two concurrent new turns MUST return ambiguous.
    baseline2 = watcher.snapshot_baseline()
    _append(rollout_a, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "a-2"}})
    _append(rollout_b, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "b-2"}})

    out2 = watcher.wait_for_turn_completion(
        baseline2,
        timeout_sec=3.0,
        start_ack_timeout_sec=1.0,
        poll_interval_sec=0.02,
        post_complete_settle_sec=0.0,
    )
    assert out2.status == "ambiguous"
    assert out2.abort_reason and "ambiguous_session" in out2.abort_reason
