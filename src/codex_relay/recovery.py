"""Failure classification, native Codex quota parsing, and smart resume wait scheduling."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import re
import time
from typing import Any

from codex_relay.state import utc_now_iso


CATEGORY_QUOTA_EXHAUSTED = "quota_exhausted"
CATEGORY_APPROVAL_REQUIRED = "approval_required"
CATEGORY_TRANSIENT_NETWORK = "transient_network"
CATEGORY_SESSION_LOCKED = "session_locked"
CATEGORY_AMBIGUOUS_SESSION = "ambiguous_session"
CATEGORY_STAGNANT_REWORK = "stagnant_rework"
CATEGORY_FATAL = "fatal"

DEFAULT_FALLBACK_QUOTA_WAITS_SEC: tuple[float, ...] = (900.0, 1800.0, 3600.0)


@dataclass(frozen=True)
class QuotaWindow:
    """One rate-limit usage window reported by Codex rollout `token_count.rate_limits`."""

    used_percent: float
    window_minutes: int | None = None
    resets_at: int | None = None

    @property
    def remaining_percent(self) -> float:
        return max(0.0, round(100.0 - float(self.used_percent), 2))

    def is_exhausted(self, threshold_percent: float = 100.0) -> bool:
        return float(self.used_percent) >= float(threshold_percent)

    def resets_at_iso(self) -> str | None:
        if self.resets_at is None:
            return None
        return datetime.fromtimestamp(self.resets_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def to_dict(self) -> dict[str, Any]:
        return {
            "used_percent": self.used_percent,
            "remaining_percent": self.remaining_percent,
            "window_minutes": self.window_minutes,
            "resets_at": self.resets_at,
            "resets_at_iso": self.resets_at_iso(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "QuotaWindow | None":
        if not isinstance(data, dict):
            return None
        raw_used = data.get("used_percent")
        if raw_used is None:
            return None
        try:
            used = float(raw_used)
        except (TypeError, ValueError):
            return None
        raw_win = data.get("window_minutes")
        raw_reset = data.get("resets_at")
        return cls(
            used_percent=used,
            window_minutes=int(raw_win) if isinstance(raw_win, (int, float)) else None,
            resets_at=int(raw_reset) if isinstance(raw_reset, (int, float)) else None,
        )


@dataclass
class QuotaSnapshot:
    """Structured snapshot of Codex rate-limit usage and reset timestamps."""

    limit_id: str | None = None
    limit_name: str | None = None
    primary: QuotaWindow | None = None
    secondary: QuotaWindow | None = None
    rate_limit_reached_type: str | None = None
    spend_control_reached: bool = False
    credits_has_credits: bool = False
    credits_unlimited: bool = False
    credits_balance: str | None = None
    captured_at: str = field(default_factory=utc_now_iso)
    source: str = "rollout"

    def windows(self) -> list[QuotaWindow]:
        return [w for w in (self.primary, self.secondary) if w is not None]

    def max_used_percent(self) -> float | None:
        vals = [w.used_percent for w in self.windows()]
        return max(vals) if vals else None

    def is_exhausted(
        self,
        *,
        soft_percent: float | None = None,
        respect_budget_limit: bool = True,
    ) -> bool:
        if self.rate_limit_reached_type:
            return True
        if respect_budget_limit and self.spend_control_reached:
            return True
        threshold = float(soft_percent) if soft_percent is not None else 100.0
        for win in self.windows():
            if win.is_exhausted(threshold):
                return True
        return False

    def next_reset_epoch(
        self,
        *,
        now_epoch: float | None = None,
        soft_percent: float | None = None,
    ) -> int | None:
        now_ts = time.time() if now_epoch is None else float(now_epoch)
        threshold = float(soft_percent) if soft_percent is not None else 100.0
        exhausted_resets = [
            w.resets_at
            for w in self.windows()
            if w.resets_at is not None and w.is_exhausted(threshold) and w.resets_at > now_ts
        ]
        if exhausted_resets:
            # If multiple windows hit limit, wait until the latest blocking window resets.
            return max(exhausted_resets)
        future_resets = [
            w.resets_at for w in self.windows() if w.resets_at is not None and w.resets_at > now_ts
        ]
        return min(future_resets) if future_resets else None

    def summary_text(self) -> str:
        parts: list[str] = []
        if self.primary is not None:
            win_lbl = _format_window_minutes(self.primary.window_minutes)
            parts.append(f"primary({win_lbl}): {self.primary.used_percent:.1f}% used")
        if self.secondary is not None:
            win_lbl = _format_window_minutes(self.secondary.window_minutes)
            parts.append(f"secondary({win_lbl}): {self.secondary.used_percent:.1f}% used")
        if self.rate_limit_reached_type:
            parts.append(f"reached={self.rate_limit_reached_type}")
        if self.spend_control_reached:
            parts.append("spend_control_reached=true")
        return ", ".join(parts) if parts else "quota info unavailable"

    def to_dict(self) -> dict[str, Any]:
        return {
            "limit_id": self.limit_id,
            "limit_name": self.limit_name,
            "primary": self.primary.to_dict() if self.primary else None,
            "secondary": self.secondary.to_dict() if self.secondary else None,
            "rate_limit_reached_type": self.rate_limit_reached_type,
            "spend_control_reached": self.spend_control_reached,
            "credits_has_credits": self.credits_has_credits,
            "credits_unlimited": self.credits_unlimited,
            "credits_balance": self.credits_balance,
            "captured_at": self.captured_at,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "QuotaSnapshot | None":
        if not isinstance(data, dict):
            return None
        return cls(
            limit_id=data.get("limit_id"),
            limit_name=data.get("limit_name"),
            primary=QuotaWindow.from_dict(data.get("primary")),
            secondary=QuotaWindow.from_dict(data.get("secondary")),
            rate_limit_reached_type=data.get("rate_limit_reached_type"),
            spend_control_reached=bool(data.get("spend_control_reached", False)),
            credits_has_credits=bool(data.get("credits_has_credits", False)),
            credits_unlimited=bool(data.get("credits_unlimited", False)),
            credits_balance=str(data["credits_balance"]) if data.get("credits_balance") is not None else None,
            captured_at=str(data.get("captured_at") or utc_now_iso()),
            source=str(data.get("source") or "rollout"),
        )

    @classmethod
    def from_rate_limits_payload(
        cls,
        rate_limits: dict[str, Any] | None,
        *,
        captured_at: str | None = None,
    ) -> "QuotaSnapshot | None":
        if not isinstance(rate_limits, dict):
            return None
        primary = QuotaWindow.from_dict(rate_limits.get("primary"))
        secondary = QuotaWindow.from_dict(rate_limits.get("secondary"))
        reached = rate_limits.get("rate_limit_reached_type")
        spend_ctrl = bool(rate_limits.get("spend_control_reached"))
        credits = rate_limits.get("credits") if isinstance(rate_limits.get("credits"), dict) else {}
        if primary is None and secondary is None and not reached and not spend_ctrl:
            return None
        return cls(
            limit_id=str(rate_limits["limit_id"]) if rate_limits.get("limit_id") is not None else None,
            limit_name=str(rate_limits["limit_name"]) if rate_limits.get("limit_name") is not None else None,
            primary=primary,
            secondary=secondary,
            rate_limit_reached_type=str(reached) if reached else None,
            spend_control_reached=spend_ctrl,
            credits_has_credits=bool(credits.get("has_credits", False)),
            credits_unlimited=bool(credits.get("unlimited", False)),
            credits_balance=str(credits["balance"]) if credits.get("balance") is not None else None,
            captured_at=captured_at or utc_now_iso(),
            source="rollout",
        )


@dataclass
class FailureClassification:
    """Structured diagnosis of a failed/interrupted step turn."""

    category: str
    retryable: bool
    should_pause: bool
    reason: str
    quota_snapshot: QuotaSnapshot | None = None
    reset_at_epoch: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.quota_snapshot is not None:
            d["quota_snapshot"] = self.quota_snapshot.to_dict()
        return d


@dataclass(frozen=True)
class QuotaWaitDecision:
    """Calculated sleep/pause decision after detecting quota exhaustion."""

    should_wait: bool
    wait_seconds: float
    resume_at_epoch: float | None
    reason: str
    used_exact_reset: bool = False

    def resume_at_iso(self) -> str | None:
        if self.resume_at_epoch is None:
            return None
        return datetime.fromtimestamp(self.resume_at_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_QUOTA_PATTERNS = (
    "usage limit",
    "rate limit",
    "rate_limit",
    "hit your limit",
    "reached your limit",
    "reached the usage limit",
    "quota exceeded",
    "insufficient_quota",
    "too many requests",
    "http 429",
    "status 429",
    "error 429",
    "spend control",
    "额度不足",
    "额度已用完",
    "达到使用上限",
    "超出限额",
    "请求过于频繁",
)

_TRANSIENT_NETWORK_PATTERNS = (
    "connection reset",
    "connection refused",
    "connection aborted",
    "network error",
    "network timeout",
    "dns",
    "temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "internal server error",
    "stream disconnected",
    "econnreset",
    "etimedout",
    "502",
    "503",
    "504",
    "网络异常",
    "连接中断",
    "服务暂时不可用",
)

_LOCKED_PATTERNS = (
    "open in another app",
    "已在另一个应用中打开",
    "locked by another app",
)

_APPROVAL_PATTERNS = (
    "approval_required",
    "waiting for approval",
    "需要人工确认",
    "等待授权",
)

_ISO_TS_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)\b")
_REL_EN_RE = re.compile(
    r"\b(?:in|after|wait)\s+(?:(\d+)\s*(?:hours|hour|hrs|hr|h)\b)?(?:[\s,]+(?:and\s+)?)?(?:(\d+)\s*(?:minutes|minute|mins|min|m)\b)?",
    re.IGNORECASE,
)
_REL_ZH_RE = re.compile(r"(?:(\d+)\s*小时)?\s*(?:(\d+)\s*分钟)")
_CLOCK_RE = re.compile(
    r"(?:at|until|after|到|至)\s*(\d{1,2}):(\d{2})\s*(am|pm)?\b",
    re.IGNORECASE,
)


def parse_reset_time_from_text(text: str, *, now: datetime | None = None) -> int | None:
    """Best-effort extraction of a future reset Unix timestamp from error or UI banner text."""
    if not text or not text.strip():
        return None
    ref = now if now is not None else datetime.now().astimezone()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    # 1. Explicit ISO-8601 timestamp
    m_iso = _ISO_TS_RE.search(text)
    if m_iso:
        raw = m_iso.group(1).replace(" ", "T")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ref.tzinfo)
            if dt.timestamp() > ref.timestamp():
                return int(dt.timestamp())
        except ValueError:
            pass

    # 2. Relative duration (English)
    for m_rel in _REL_EN_RE.finditer(text):
        hrs = int(m_rel.group(1)) if m_rel.group(1) else 0
        mins = int(m_rel.group(2)) if m_rel.group(2) else 0
        if hrs > 0 or mins > 0:
            return int((ref + timedelta(hours=hrs, minutes=mins)).timestamp())

    # 3. Relative duration (Chinese)
    m_zh = _REL_ZH_RE.search(text)
    if m_zh:
        hrs = int(m_zh.group(1)) if m_zh.group(1) else 0
        mins = int(m_zh.group(2)) if m_zh.group(2) else 0
        if hrs > 0 or mins > 0:
            return int((ref + timedelta(hours=hrs, minutes=mins)).timestamp())

    # 4. Local wall-clock time (e.g. "try again at 6:00 AM" / "try again at 06:30")
    m_clk = _CLOCK_RE.search(text)
    if m_clk:
        hour = int(m_clk.group(1))
        minute = int(m_clk.group(2))
        ampm = (m_clk.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= ref:
                candidate += timedelta(days=1)
            return int(candidate.timestamp())

    return None


def classify_failure(
    *,
    turn_status: str,
    abort_reason: str | None = None,
    reply_text: str = "",
    error_text: str = "",
    quota_snapshot: QuotaSnapshot | None = None,
    ui_quota_hint: str = "",
    pause_at_used_percent: float | None = None,
    pause_on_budget_limit: bool = True,
    now_epoch: float | None = None,
) -> FailureClassification:
    """Classify a failed, aborted, paused, or timed-out turn into an actionable recovery category."""
    status = (turn_status or "").strip().lower()
    combined = "\n".join(p for p in (abort_reason or "", error_text or "", ui_quota_hint or "", reply_text[:600]) if p)
    low = combined.lower()
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    ref_dt = datetime.fromtimestamp(now_ts).astimezone()

    # 1. Explicit approval required
    if status == "approval_required" or any(p in low for p in _APPROVAL_PATTERNS):
        return FailureClassification(
            category=CATEGORY_APPROVAL_REQUIRED,
            retryable=False,
            should_pause=True,
            reason=abort_reason or "Codex Desktop requested manual approval.",
            quota_snapshot=quota_snapshot,
        )

    # 2. Ambiguous multi-session binding
    if status == "ambiguous" or "ambiguous_session" in low:
        return FailureClassification(
            category=CATEGORY_AMBIGUOUS_SESSION,
            retryable=False,
            should_pause=True,
            reason=abort_reason or "Ambiguous concurrent Codex sessions detected.",
            quota_snapshot=quota_snapshot,
        )

    # 3. Stagnant rework loop
    if "stagnant_rework" in low:
        return FailureClassification(
            category=CATEGORY_STAGNANT_REWORK,
            retryable=False,
            should_pause=False,
            reason=abort_reason or error_text or "Stagnant rework loop detected.",
            quota_snapshot=quota_snapshot,
        )

    # 4. Quota / rate-limit / spend-control exhaustion (native rollout signal OR text/UI signal)
    quota_by_snapshot = (
        quota_snapshot is not None
        and quota_snapshot.is_exhausted(
            soft_percent=pause_at_used_percent,
            respect_budget_limit=pause_on_budget_limit,
        )
    )
    quota_by_text = status == "quota_exhausted" or bool(ui_quota_hint) or any(p in low for p in _QUOTA_PATTERNS)
    if quota_by_snapshot or quota_by_text:
        reset_epoch = (
            quota_snapshot.next_reset_epoch(now_epoch=now_ts, soft_percent=pause_at_used_percent)
            if quota_snapshot is not None
            else None
        )
        if reset_epoch is None:
            reset_epoch = parse_reset_time_from_text(combined, now=ref_dt)
        detail = (
            quota_snapshot.summary_text()
            if quota_snapshot is not None
            else (ui_quota_hint or abort_reason or "Codex usage/rate limit reached")
        )
        return FailureClassification(
            category=CATEGORY_QUOTA_EXHAUSTED,
            retryable=True,
            should_pause=False,
            reason=f"Quota exhausted: {detail}",
            quota_snapshot=quota_snapshot,
            reset_at_epoch=reset_epoch,
        )

    # 5. Session locked by another app
    if any(p in low for p in _LOCKED_PATTERNS):
        return FailureClassification(
            category=CATEGORY_SESSION_LOCKED,
            retryable=True,
            should_pause=False,
            reason=abort_reason or error_text or "Codex session locked by another application.",
            quota_snapshot=quota_snapshot,
        )

    # 6. Transient network or upstream model service outage
    if any(p in low for p in _TRANSIENT_NETWORK_PATTERNS):
        return FailureClassification(
            category=CATEGORY_TRANSIENT_NETWORK,
            retryable=True,
            should_pause=False,
            reason=abort_reason or error_text or "Transient network or model service error.",
            quota_snapshot=quota_snapshot,
        )

    # 7. Default non-recoverable failure
    return FailureClassification(
        category=CATEGORY_FATAL,
        retryable=False,
        should_pause=False,
        reason=abort_reason or error_text or f"Turn ended with status={status or 'unknown'}",
        quota_snapshot=quota_snapshot,
    )


def compute_quota_wait_plan(
    *,
    reset_at_epoch: int | None,
    now_epoch: float,
    buffer_sec: float = 45.0,
    max_wait_hours: float = 6.0,
    deadline_epoch: float | None = None,
    attempt_index: int = 1,
    fallback_waits_sec: tuple[float, ...] = DEFAULT_FALLBACK_QUOTA_WAITS_SEC,
) -> QuotaWaitDecision:
    """Compute whether to sleep until quota reset or pause cleanly under configured bounds."""
    if max_wait_hours <= 0:
        return QuotaWaitDecision(
            should_wait=False,
            wait_seconds=0.0,
            resume_at_epoch=None,
            reason="quota_wait_disabled (max_quota_wait_hours <= 0)",
            used_exact_reset=False,
        )

    used_exact = False
    if reset_at_epoch is not None and reset_at_epoch > now_epoch:
        wait_sec = max(5.0, (float(reset_at_epoch) - float(now_epoch)) + max(0.0, float(buffer_sec)))
        used_exact = True
    else:
        idx = max(0, min(attempt_index - 1, len(fallback_waits_sec) - 1))
        wait_sec = float(fallback_waits_sec[idx])

    max_wait_sec = float(max_wait_hours) * 3600.0
    if wait_sec > max_wait_sec:
        return QuotaWaitDecision(
            should_wait=False,
            wait_seconds=wait_sec,
            resume_at_epoch=now_epoch + wait_sec,
            reason=(
                f"exceeds_max_quota_wait ({wait_sec / 3600.0:.2f}h > {max_wait_hours:.2f}h)"
            ),
            used_exact_reset=used_exact,
        )

    resume_at = now_epoch + wait_sec
    if deadline_epoch is not None and resume_at >= deadline_epoch:
        return QuotaWaitDecision(
            should_wait=False,
            wait_seconds=wait_sec,
            resume_at_epoch=resume_at,
            reason="exceeds_night_deadline (quota reset occurs after configured stop_at/max_runtime)",
            used_exact_reset=used_exact,
        )

    return QuotaWaitDecision(
        should_wait=True,
        wait_seconds=wait_sec,
        resume_at_epoch=resume_at,
        reason="exact_reset_timestamp" if used_exact else f"fallback_backoff_attempt_{attempt_index}",
        used_exact_reset=used_exact,
    )


def _format_window_minutes(minutes: int | None) -> str:
    if not minutes or minutes <= 0:
        return "window"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"
