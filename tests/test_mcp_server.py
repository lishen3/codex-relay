"""Unit tests for the stdio JSON-RPC 2.0 MCP server."""
from __future__ import annotations

from pathlib import Path

from codex_relay.config import RelayConfig
from codex_relay.drivers.mock import MockDesktopDriver
from codex_relay.mcp_server import RelayMcpServer


def test_mcp_server_initialize_list_and_send_and_wait(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    tid = "12345678-1234-1234-1234-123456789abc"
    rollout = codex_home / "sessions" / "2026" / "12" / "27" / f"rollout-2026-12-27T12-00-00-{tid}.jsonl"

    cfg = RelayConfig(
        codex_home=codex_home,
        poll_interval_sec=0.02,
        start_ack_timeout_sec=2.0,
        post_complete_settle_sec=0.0,
        state_dir=tmp_path / "state",
    )
    driver = MockDesktopDriver(rollout, thread_id=tid, delay_sec=0.02)
    server = RelayMcpServer(cfg, driver_factory=lambda: driver)

    init_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "codex-relay"

    list_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert list_resp is not None
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert {"relay_doctor", "relay_list_sessions", "relay_send_and_wait", "relay_run_plan", "relay_status"} <= tool_names

    call_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "relay_send_and_wait",
                "arguments": {"prompt": "Hello via MCP", "timeout_sec": 5.0, "start_ack_timeout_sec": 2.0},
            },
        }
    )
    assert call_resp is not None
    assert call_resp["result"]["isError"] is False
    sc = call_resp["result"]["structuredContent"]
    assert sc["status"] == "completed"
    assert sc["thread_id"] == tid
    assert "Hello via MCP" in sc["last_agent_message"]
