"""Unit & end-to-end tests for failure classification, native Codex quota parsing, and auto-resume."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from codex_relay.config import RelayConfig
from codex_relay.drivers.mock import MockDesktopDriver
from codex_relay.night_mode import NightModeConfig
from codex_relay.notifier import NotificationConfig, Notifier
from codex_relay.plan import PlanStep, RelayPlan
from codex_relay.recovery import (
    CATEGORY_AMBIGUOUS_SESSION,
    CATEGORY_APPROVAL_REQUIRED,
    CATEGORY_FATAL,
    CATEGORY_QUOTA_EXHAUSTED,
    CATEGORY_SESSION_LOCKED,
    CATEGORY_STAGNANT_REWORK,
    CATEGORY_TRANSIENT_NETWORK,
    QuotaSnapshot,
    classify_failure,
    compute_quota_wait_plan,
    parse_reset_time_from_text,
)
from codex_relay.runner import RelayRunner
from codex_relay.watcher import RolloutWatcher


def test_parse_native_codex_rate_limits_and_watcher_read_latest_quota(tmp_path: Path) -> None:
    tid = "01a2b635-2ad5-71a0-ba2e-c4697e0368db"
    rollout = tmp_path / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T02-00-00-{tid}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": "2026-12-28T02:10:00Z",
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "limit_id": "codex",
                "limit_name": None,
                "primary": {
                    "used_percent": 100.0,
                    "window_minutes": 300,
                    "resets_at": 1800014400,
                },
                "secondary": {
                    "used_percent": 42.0,
                    "window_minutes": 10080,
                    "resets_at": 1800500000,
                },
                "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                "spend_control_reached": False,
                "rate_limit_reached_type": "primary",
            },
        },
    }
    rollout.write_text(json.dumps(record) + "\n", encoding="utf-8")

    watcher = RolloutWatcher(tmp_path)
    snap = watcher.read_latest_quota()
    assert snap is not None
    assert snap.limit_id == "codex"
    assert snap.primary is not None and snap.primary.used_percent == 100.0
    assert snap.secondary is not None and snap.secondary.remaining_percent == 58.0
    assert snap.is_exhausted() is True
    assert snap.next_reset_epoch(now_epoch=1800000000) == 1800014400


def test_parse_reset_time_from_text_variants() -> None:
    ref = datetime(2026, 12, 28, 2, 10, 0, tzinfo=timezone.utc)
    ts_rel = parse_reset_time_from_text("You've hit your usage limit. Try again in 2 hours 30 minutes.", now=ref)
    assert ts_rel == int(datetime(2026, 12, 28, 4, 40, 0, tzinfo=timezone.utc).timestamp())

    ts_zh = parse_reset_time_from_text("当前额度已用完，请等待 45 分钟后重试", now=ref)
    assert ts_zh == int(datetime(2026, 12, 28, 2, 55, 0, tzinfo=timezone.utc).timestamp())

    ts_clock = parse_reset_time_from_text("Usage limit reached. Try again at 06:00.", now=ref)
    assert ts_clock == int(datetime(2026, 12, 28, 6, 0, 0, tzinfo=timezone.utc).timestamp())

    # Clock time earlier than current time wraps to next day.
    ts_next_day = parse_reset_time_from_text("Try again at 01:30.", now=ref)
    assert ts_next_day == int(datetime(2026, 12, 29, 1, 30, 0, tzinfo=timezone.utc).timestamp())


def test_classify_failure_all_seven_categories() -> None:
    snap = QuotaSnapshot.from_rate_limits_payload(
        {"primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 1800003600}}
    )
    assert classify_failure(turn_status="aborted", quota_snapshot=snap, now_epoch=1800000000).category == CATEGORY_QUOTA_EXHAUSTED
    assert classify_failure(turn_status="approval_required", abort_reason="Approve command?").category == CATEGORY_APPROVAL_REQUIRED
    assert classify_failure(turn_status="ambiguous", abort_reason="ambiguous_session").category == CATEGORY_AMBIGUOUS_SESSION
    assert classify_failure(turn_status="completed", error_text="stagnant_rework: identical").category == CATEGORY_STAGNANT_REWORK
    assert classify_failure(turn_status="driver_error", error_text="已在另一个应用中打开").category == CATEGORY_SESSION_LOCKED
    assert classify_failure(turn_status="aborted", abort_reason="HTTP 503 service unavailable").category == CATEGORY_TRANSIENT_NETWORK
    assert classify_failure(turn_status="aborted", abort_reason="user_cancelled").category == CATEGORY_FATAL


def test_compute_quota_wait_plan_bounds() -> None:
    now = 1800000000.0
    # 1. Exact reset 1 hour away + 45s buffer -> wait allowed
    d_ok = compute_quota_wait_plan(
        reset_at_epoch=int(now + 3600),
        now_epoch=now,
        buffer_sec=45.0,
        max_wait_hours=6.0,
        deadline_epoch=now + 8 * 3600,
    )
    assert d_ok.should_wait is True
    assert d_ok.used_exact_reset is True
    assert d_ok.wait_seconds == 3645.0

    # 2. Reset 10 hours away > max_wait_hours=6 -> pause instead of waiting
    d_too_long = compute_quota_wait_plan(
        reset_at_epoch=int(now + 10 * 3600),
        now_epoch=now,
        max_wait_hours=6.0,
        deadline_epoch=None,
    )
    assert d_too_long.should_wait is False
    assert "exceeds_max_quota_wait" in d_too_long.reason

    # 3. Reset occurs after night deadline -> pause instead of waiting
    d_past_deadline = compute_quota_wait_plan(
        reset_at_epoch=int(now + 3 * 3600),
        now_epoch=now,
        max_wait_hours=6.0,
        deadline_epoch=now + 2 * 3600,
    )
    assert d_past_deadline.should_wait is False
    assert "exceeds_night_deadline" in d_past_deadline.reason


def test_runner_waits_for_quota_reset_and_auto_resumes_to_completion(tmp_path: Path) -> None:
    """End-to-end simulation: hit quota on step-2 -> sleep until exact resets_at -> auto-resume -> pass all steps."""
    codex_home = tmp_path / ".codex"
    tid = "55555555-6666-7777-8888-999999999999"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T02-00-00-{tid}.jsonl"

    virtual_now = [1800000000.0]
    sleeps: list[float] = []
    sent_events: list[dict] = []

    def fake_clock() -> float:
        return virtual_now[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        virtual_now[0] += sec

    def fake_post(url: str, body: bytes, headers: dict, timeout: float) -> tuple[int, str]:
        sent_events.append(json.loads(body.decode("utf-8")))
        return 200, '{"code":0}'

    # Attempt 1 (step-1): succeeds
    # Attempt 2 (step-2): hits quota limit with exact resets_at = now + 7200s
    # Attempt 3 (step-2 after resume): succeeds cleanly!
    def responder(prompt: str, idx: int) -> tuple[str, str]:
        if idx == 2:
            return "aborted", "rate_limit_exceeded"
        return "completed", f"Done attempt {idx}"

    def rate_limits_provider(prompt: str, idx: int) -> dict:
        if idx == 2:
            return {
                "limit_id": "codex",
                "primary": {
                    "used_percent": 100.0,
                    "window_minutes": 300,
                    "resets_at": int(virtual_now[0] + 7200),
                },
                "rate_limit_reached_type": "primary",
            }
        return {
            "limit_id": "codex",
            "primary": {"used_percent": 15.0, "window_minutes": 300, "resets_at": int(virtual_now[0] + 18000)},
        }

    driver = MockDesktopDriver(
        rollout,
        thread_id=tid,
        cwd=tmp_path,
        responder=responder,
        rate_limits_provider=rate_limits_provider,
        delay_sec=0.02,
    )
    cfg = RelayConfig(
        codex_home=codex_home,
        poll_interval_sec=0.02,
        start_ack_timeout_sec=2.0,
        post_complete_settle_sec=0.0,
        state_dir=tmp_path / "state",
    )
    notifier = Notifier(
        NotificationConfig(feishu_webhook="https://open.feishu.cn/mock"),
        http_post=fake_post,
    )
    runner = RelayRunner(
        driver,
        RolloutWatcher(codex_home),
        cfg,
        notifier=notifier,
        clock_fn=fake_clock,
        sleep_fn=fake_sleep,
    )

    plan = RelayPlan(
        name="overnight-quota-demo",
        cwd=str(tmp_path),
        night_mode=NightModeConfig(
            enabled=True,
            max_runtime_hours=8.0,
            max_quota_wait_hours=6.0,
            quota_resume_buffer_sec=30.0,
            git_branch_guard=False,
            generate_morning_report=True,
        ),
        steps=[
            PlanStep(id="step-1", title="登录模块", prompt="Implement login"),
            PlanStep(id="step-2", title="支付模块", prompt="Implement payment"),
        ],
    )

    summary = runner.run_plan(plan)
    assert summary.status == "completed"
    assert summary.passed_steps == 2
    assert summary.quota_waits_count == 1
    assert sleeps == [7230.0]  # Exact 7200s reset + 30s buffer!
    assert len(driver.sent_prompts) == 3
    assert summary.morning_report_path is not None and summary.morning_report_path.is_file()
    morning_md = summary.morning_report_path.read_text(encoding="utf-8")
    assert "额度等待" in morning_md and "120.5" in morning_md
    # Feishu received: quota_wait, quota_resumed, finished
    assert len(sent_events) == 3
    assert "额度不足" in sent_events[0]["card"]["header"]["title"]["content"]
    assert "额度已恢复" in sent_events[1]["card"]["header"]["title"]["content"]
    assert "全部完成" in sent_events[2]["card"]["header"]["title"]["content"]
