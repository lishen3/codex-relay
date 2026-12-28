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
    assert {
        "relay_doctor",
        "relay_list_sessions",
        "relay_send_and_wait",
        "relay_run_plan",
        "relay_status",
        "relay_iteration_init",
        "relay_audit_run",
        "relay_prepare_judge_brief",
        "relay_record_review",
        "relay_iteration_status",
    } <= tool_names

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


def test_mcp_autonomous_review_and_replan_tools(tmp_path: Path) -> None:
    import sys

    cfg = RelayConfig(codex_home=tmp_path / ".codex", state_dir=tmp_path / "state")
    server = RelayMcpServer(cfg)

    init_iter = server.call_tool(
        "relay_iteration_init",
        {
            "goal": "Ship reliable parser",
            "cwd": str(tmp_path),
            "acceptance_criteria": ["Unit tests pass", "Edge cases handled"],
            "target_score": 85,
            "max_rounds": 3,
        },
    )
    session_path = init_iter["session_path"]

    audit_res = server.call_tool(
        "relay_audit_run",
        {
            "cwd": str(tmp_path),
            "checks": [f'"{sys.executable}" -c "print(\'ok\')"'],
            "prefix": "round_01",
        },
    )
    assert audit_res["all_required_checks_passed"] is True
    assert Path(audit_res["audit_json_path"]).is_file()

    brief1 = server.call_tool(
        "relay_prepare_judge_brief",
        {
            "session_path": session_path,
            "audit_json_path": audit_res["audit_json_path"],
            "audit_md_path": audit_res["audit_md_path"],
        },
    )
    assert brief1["round_num"] == 1
    assert "Phase A — Blind Problem Discovery" in brief1["judge_brief"]

    rev1 = server.call_tool(
        "relay_record_review",
        {
            "session_path": session_path,
            "score": 74,
            "verdict": "replan",
            "summary": "Missing edge cases",
            "judge_mode": "fresh_ephemeral",
            "judge_session_id": "mcp-judge-1",
            "gaps": ["Handle empty payload"],
            "audit_json_path": audit_res["audit_json_path"],
            "audit_md_path": audit_res["audit_md_path"],
        },
    )
    assert rev1["should_continue"] is True
    assert rev1["recommended_action"] == "replan_and_run_next_round"

    rev2 = server.call_tool(
        "relay_record_review",
        {
            "session_path": session_path,
            "score": 90,
            "verdict": "accept",
            "summary": "High quality achieved",
            "judge_mode": "fresh_ephemeral",
            "judge_session_id": "mcp-judge-2",
            "criterion_judgments": [
                {"criterion_id": "ac-01", "status": "pass", "evidence": "Unit tests green"},
                {"criterion_id": "ac-02", "status": "pass", "evidence": "Edge cases verified"},
            ],
            "gaps": [],
            "audit_json_path": audit_res["audit_json_path"],
        },
    )
    assert rev2["should_continue"] is False
    assert rev2["status"] == "accepted"

    status = server.call_tool("relay_iteration_status", {"session_path": session_path})
    assert status["status"] == "accepted"
    assert len(status["rounds"]) == 2
