"""Zero-dependency mobile & webhook notifications (Feishu, WeCom, ServerChan/WeChat, Telegram, DingTalk)."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_NOTIFY_EVENTS: tuple[str, ...] = (
    "quota_wait",
    "quota_resumed",
    "approval_required",
    "step_failed",
    "round_progress",
    "paused",
    "finished",
    "test",
)


@dataclass
class NotificationEvent:
    """Structured event emitted by codex-relay during unattended runs."""

    event_type: str  # quota_wait | quota_resumed | approval_required | step_failed | paused | finished | test
    title: str
    summary: str
    plan_name: str = ""
    progress: str = ""
    level: str = "info"  # info | success | warning | error
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class NotificationConfig:
    """Multi-channel notification configuration (supports env-var fallback, never leaks secrets)."""

    feishu_webhook: str | None = None
    feishu_secret: str | None = None
    wecom_webhook: str | None = None
    serverchan_key: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    dingtalk_webhook: str | None = None
    generic_webhook: str | None = None
    events: tuple[str, ...] = DEFAULT_NOTIFY_EVENTS
    timeout_sec: float = 10.0

    def has_any_channel(self) -> bool:
        return bool(
            self.feishu_webhook
            or self.wecom_webhook
            or self.serverchan_key
            or (self.telegram_bot_token and self.telegram_chat_id)
            or self.dingtalk_webhook
            or self.generic_webhook
        )

    def configured_channels(self) -> list[str]:
        ch: list[str] = []
        if self.feishu_webhook:
            ch.append("feishu")
        if self.wecom_webhook:
            ch.append("wecom")
        if self.serverchan_key:
            ch.append("wechat_serverchan")
        if self.telegram_bot_token and self.telegram_chat_id:
            ch.append("telegram")
        if self.dingtalk_webhook:
            ch.append("dingtalk")
        if self.generic_webhook:
            ch.append("webhook")
        return ch

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any] | None = None,
        *,
        use_env: bool = True,
    ) -> "NotificationConfig":
        raw = data if isinstance(data, dict) else {}

        def _pick(key: str, env_key: str) -> str | None:
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if use_env:
                env_val = os.environ.get(env_key, "").strip()
                if env_val:
                    return env_val
            return None

        raw_events = raw.get("events")
        if isinstance(raw_events, (list, tuple)) and raw_events:
            events = tuple(str(e).strip() for e in raw_events if str(e).strip())
        else:
            events = DEFAULT_NOTIFY_EVENTS

        return cls(
            feishu_webhook=_pick("feishu_webhook", "CODEX_RELAY_FEISHU_WEBHOOK"),
            feishu_secret=_pick("feishu_secret", "CODEX_RELAY_FEISHU_SECRET"),
            wecom_webhook=_pick("wecom_webhook", "CODEX_RELAY_WECOM_WEBHOOK"),
            serverchan_key=_pick("serverchan_key", "CODEX_RELAY_SERVERCHAN_KEY"),
            telegram_bot_token=_pick("telegram_bot_token", "CODEX_RELAY_TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_pick("telegram_chat_id", "CODEX_RELAY_TELEGRAM_CHAT_ID"),
            dingtalk_webhook=_pick("dingtalk_webhook", "CODEX_RELAY_DINGTALK_WEBHOOK"),
            generic_webhook=_pick("generic_webhook", "CODEX_RELAY_WEBHOOK_URL"),
            events=events,
            timeout_sec=max(1.0, float(raw.get("timeout_sec", 10.0))),
        )


def _feishu_sign(secret: str, timestamp: int) -> str:
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_feishu_payload(event: NotificationEvent, *, secret: str | None = None) -> dict[str, Any]:
    """Build a polished Feishu Interactive Card payload."""
    color_map = {
        "success": "green",
        "warning": "orange",
        "error": "red",
        "info": "blue",
    }
    template = color_map.get(event.level, "blue")

    md_lines: list[str] = []
    if event.plan_name:
        md_lines.append(f"**计划名称**：{event.plan_name}")
    if event.progress:
        md_lines.append(f"**当前进度**：{event.progress}")
    if event.summary:
        md_lines.append(f"**状态摘要**：{event.summary}")
    for k, v in event.details.items():
        if v is not None and str(v).strip() != "":
            md_lines.append(f"**{k}**：{v}")

    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": event.title},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": "\n".join(md_lines)},
                },
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "plain_text", "content": f"Codex Relay · event={event.event_type}"}
                    ],
                },
            ],
        },
    }
    if secret:
        ts = int(time.time())
        payload["timestamp"] = str(ts)
        payload["sign"] = _feishu_sign(secret, ts)
    return payload


def build_wecom_payload(event: NotificationEvent) -> dict[str, Any]:
    """Build a WeCom (企业微信) rich Markdown robot payload."""
    tone_map = {
        "success": "info",
        "warning": "warning",
        "error": "warning",
        "info": "comment",
    }
    tone = tone_map.get(event.level, "comment")
    lines = [f"### {event.title}"]
    if event.plan_name:
        lines.append(f"> **计划**：{event.plan_name}")
    if event.progress:
        lines.append(f"> **进度**：<font color=\"{tone}\">{event.progress}</font>")
    if event.summary:
        lines.append(f"> **摘要**：{event.summary}")
    for k, v in event.details.items():
        if v is not None and str(v).strip() != "":
            lines.append(f"> **{k}**：{v}")
    return {"msgtype": "markdown", "markdown": {"content": "\n".join(lines)}}


def build_serverchan_form(event: NotificationEvent) -> dict[str, str]:
    """Build a ServerChan (个人微信推送) form payload."""
    lines: list[str] = []
    if event.plan_name:
        lines.append(f"- **计划**：{event.plan_name}")
    if event.progress:
        lines.append(f"- **进度**：{event.progress}")
    if event.summary:
        lines.append(f"- **摘要**：{event.summary}")
    for k, v in event.details.items():
        if v is not None and str(v).strip() != "":
            lines.append(f"- **{k}**：{v}")
    return {"title": event.title[:64], "desp": "\n\n".join(lines)}


def build_telegram_payload(event: NotificationEvent, chat_id: str) -> dict[str, Any]:
    lines = [f"{event.title}"]
    if event.plan_name:
        lines.append(f"计划: {event.plan_name}")
    if event.progress:
        lines.append(f"进度: {event.progress}")
    if event.summary:
        lines.append(f"摘要: {event.summary}")
    for k, v in event.details.items():
        if v is not None and str(v).strip() != "":
            lines.append(f"{k}: {v}")
    return {"chat_id": chat_id, "text": "\n".join(lines)}


def build_dingtalk_payload(event: NotificationEvent) -> dict[str, Any]:
    lines = [f"### {event.title}", ""]
    if event.plan_name:
        lines.append(f"- **计划**：{event.plan_name}")
    if event.progress:
        lines.append(f"- **进度**：{event.progress}")
    if event.summary:
        lines.append(f"- **摘要**：{event.summary}")
    for k, v in event.details.items():
        if v is not None and str(v).strip() != "":
            lines.append(f"- **{k}**：{v}")
    return {"msgtype": "markdown", "markdown": {"title": event.title, "text": "\n".join(lines)}}


def build_generic_payload(event: NotificationEvent) -> dict[str, Any]:
    return {
        "source": "codex-relay",
        "event_type": event.event_type,
        "level": event.level,
        "title": event.title,
        "plan_name": event.plan_name,
        "progress": event.progress,
        "summary": event.summary,
        "details": dict(event.details),
    }


def _default_http_post(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout_sec: float,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        status = getattr(resp, "status", 200)
        text = resp.read().decode("utf-8", errors="replace")[:400]
        return int(status), text


class Notifier:
    """Dispatches non-blocking, fault-tolerant notifications across all configured channels."""

    def __init__(
        self,
        config: NotificationConfig | None = None,
        *,
        http_post: Callable[[str, bytes, dict[str, str], float], tuple[int, str]] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config or NotificationConfig.from_dict(None, use_env=True)
        self._post = http_post or _default_http_post
        self._log = on_log or (lambda msg: None)

    def notify(self, event: NotificationEvent) -> dict[str, dict[str, Any]]:
        """Send an event to every configured channel; never raises on network errors."""
        if not self.config.has_any_channel():
            return {}
        if event.event_type != "test" and self.config.events and event.event_type not in self.config.events:
            return {}

        results: dict[str, dict[str, Any]] = {}

        if self.config.feishu_webhook:
            results["feishu"] = self._send_json(
                self.config.feishu_webhook,
                build_feishu_payload(event, secret=self.config.feishu_secret),
            )

        if self.config.wecom_webhook:
            results["wecom"] = self._send_json(
                self.config.wecom_webhook,
                build_wecom_payload(event),
            )

        if self.config.serverchan_key:
            url = f"https://sctapi.ftqq.com/{self.config.serverchan_key}.send"
            results["wechat_serverchan"] = self._send_form(url, build_serverchan_form(event))

        if self.config.telegram_bot_token and self.config.telegram_chat_id:
            url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
            results["telegram"] = self._send_json(
                url,
                build_telegram_payload(event, self.config.telegram_chat_id),
            )

        if self.config.dingtalk_webhook:
            results["dingtalk"] = self._send_json(
                self.config.dingtalk_webhook,
                build_dingtalk_payload(event),
            )

        if self.config.generic_webhook:
            results["webhook"] = self._send_json(
                self.config.generic_webhook,
                build_generic_payload(event),
            )

        return results

    def _send_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        return self._dispatch(url, body, headers)

    def _send_form(self, url: str, fields: dict[str, str]) -> dict[str, Any]:
        body = urllib.parse.urlencode(fields).encode("utf-8")
        headers = {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}
        return self._dispatch(url, body, headers)

    def _dispatch(self, url: str, body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        try:
            status, resp_text = self._post(url, body, headers, self.config.timeout_sec)
            ok = 200 <= status < 300
            if not ok:
                self._log(f"[notify] non-2xx response ({status}): {resp_text[:160]}")
            return {"ok": ok, "status": status, "response": resp_text[:200]}
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            self._log(f"[notify] delivery failed: {exc}")
            return {"ok": False, "status": 0, "error": str(exc)}
