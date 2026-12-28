"""Unit tests for Feishu, WeCom, ServerChan (WeChat), Telegram, DingTalk, and generic webhook notifications."""
from __future__ import annotations

import json
from pathlib import Path
import urllib.error
import urllib.parse

from codex_relay.config import RelayConfig
from codex_relay.mcp_server import RelayMcpServer
from codex_relay.notifier import (
    NotificationConfig,
    NotificationEvent,
    Notifier,
    build_feishu_payload,
    build_serverchan_form,
    build_wecom_payload,
)


def test_feishu_wecom_and_serverchan_payloads() -> None:
    ev = NotificationEvent(
        event_type="approval_required",
        level="warning",
        title="Codex Relay 需要人工确认",
        plan_name="夜间托管",
        progress="已完成 7/10 项任务",
        summary="当前任务需要人工确认，已暂停。",
        details={"自动返工": "2 次", "托管分支": "codex-relay/night-20261228-2330"},
    )

    fs = build_feishu_payload(ev, secret="my-secret")
    assert fs["msg_type"] == "interactive"
    assert fs["card"]["header"]["template"] == "orange"
    assert "sign" in fs and "timestamp" in fs
    assert "已完成 7/10 项任务" in fs["card"]["elements"][0]["text"]["content"]

    wc = build_wecom_payload(ev)
    assert wc["msgtype"] == "markdown"
    assert "Codex Relay 需要人工确认" in wc["markdown"]["content"]
    assert "warning" in wc["markdown"]["content"]

    sc = build_serverchan_form(ev)
    assert sc["title"] == "Codex Relay 需要人工确认"
    assert "已完成 7/10 项任务" in sc["desp"]


def test_notifier_dispatches_multiple_channels_and_swallows_network_errors() -> None:
    captured: list[tuple[str, bytes, dict[str, str]]] = []

    def fake_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
        if "broken.invalid" in url:
            raise urllib.error.URLError("DNS lookup failed")
        captured.append((url, body, headers))
        return 200, "ok"

    cfg = NotificationConfig(
        feishu_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        wecom_webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
        serverchan_key="SCT123456",
        generic_webhook="https://broken.invalid/hook",
    )
    notifier = Notifier(cfg, http_post=fake_post)
    res = notifier.notify(
        NotificationEvent(
            event_type="finished",
            level="success",
            title="任务完成",
            plan_name="demo",
            progress="3/3",
            summary="全部通过",
        )
    )
    assert res["feishu"]["ok"] is True
    assert res["wecom"]["ok"] is True
    assert res["wechat_serverchan"]["ok"] is True
    assert res["webhook"]["ok"] is False
    assert "DNS lookup failed" in res["webhook"]["error"]
    assert len(captured) == 3

    # Verify ServerChan form encoding
    sc_body = urllib.parse.parse_qs(captured[2][1].decode("utf-8"))
    assert sc_body["title"] == ["任务完成"]


def test_notification_config_reads_env_vars(monkeypatch) -> None:
    monkeypatch.setenv("CODEX_RELAY_FEISHU_WEBHOOK", "https://feishu.example/hook")
    monkeypatch.setenv("CODEX_RELAY_WECOM_WEBHOOK", "https://wecom.example/hook")
    monkeypatch.setenv("CODEX_RELAY_SERVERCHAN_KEY", "SCT_ENV_KEY")
    cfg = NotificationConfig.from_dict(None, use_env=True)
    assert cfg.feishu_webhook == "https://feishu.example/hook"
    assert cfg.wecom_webhook == "https://wecom.example/hook"
    assert cfg.serverchan_key == "SCT_ENV_KEY"
    assert set(cfg.configured_channels()) == {"feishu", "wecom", "wechat_serverchan"}


def test_mcp_server_exposes_and_calls_relay_quota(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "abababab-1234-5678-90ab-cdcdcdcdcdcd"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28T01-00-00-{tid}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-28T01:05:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "limit_id": "codex",
                        "primary": {"used_percent": 28.5, "window_minutes": 300, "resets_at": 1800010000},
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    server = RelayMcpServer(RelayConfig(codex_home=codex_home, state_dir=tmp_path / "state"))
    tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert tools_resp is not None
    names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert "relay_quota" in names

    q_res = server.call_tool("relay_quota", {})
    assert q_res["found"] is True
    assert q_res["primary"]["used_percent"] == 28.5
    assert q_res["primary"]["remaining_percent"] == 71.5
