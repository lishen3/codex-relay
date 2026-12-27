"""Zero-dependency stdio MCP server exposing codex-relay tools to orchestrator agents."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from codex_relay import __version__
from codex_relay.config import RelayConfig
from codex_relay.drivers.base import RelayDriver
from codex_relay.drivers.cua_desktop import CuaDesktopDriver
from codex_relay.plan import load_plan
from codex_relay.runner import RelayRunner
from codex_relay.state import load_checkpoint
from codex_relay.watcher import RolloutWatcher


TOOLS: list[dict[str, Any]] = [
    {
        "name": "relay_doctor",
        "description": "Check cua-driver readiness, Codex sessions directory, and visible Codex Desktop window.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "relay_list_sessions",
        "description": "List recent local Codex sessions discovered from ~/.codex/sessions rollout logs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 15},
                "cwd_filter": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_send_and_wait",
        "description": "Visibly send one prompt to the live Codex Desktop window via GUI and wait for rollout task_complete.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "thread_id": {"type": "string"},
                "title_hint": {"type": "string"},
                "timeout_sec": {"type": "number", "minimum": 5, "default": 1800},
                "start_ack_timeout_sec": {"type": "number", "minimum": 2, "default": 45},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_run_plan",
        "description": "Run a multi-step YAML/JSON plan visibly inside Codex Desktop with local verification and auto-rework.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan_path": {"type": "string", "minLength": 1},
                "thread_id": {"type": "string"},
                "resume_from": {"type": "string"},
            },
            "required": ["plan_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_status",
        "description": "Read a codex-relay checkpoint file and return step statuses and run metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {"checkpoint_path": {"type": "string", "minLength": 1}},
            "required": ["checkpoint_path"],
            "additionalProperties": False,
        },
    },
]


class RelayMcpServer:
    """Standard JSON-RPC 2.0 MCP server over stdio."""

    def __init__(
        self,
        config: RelayConfig | None = None,
        *,
        driver_factory: Any = None,
    ) -> None:
        self.config = config or RelayConfig()
        self.watcher = RolloutWatcher(self.config.codex_home)
        self._driver_factory = driver_factory or (lambda: CuaDesktopDriver(self.config))
        self._driver: RelayDriver | None = None

    def _get_driver(self) -> RelayDriver:
        if self._driver is None:
            self._driver = self._driver_factory()
        return self._driver

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "relay_doctor":
            health = self._get_driver().health_check()
            return {
                "ok": health.ok,
                "driver": health.driver_name,
                "message": health.message,
                "codex_home": str(self.config.codex_home),
                "sessions_dir_exists": self.config.sessions_dir.is_dir(),
                "window": {
                    "pid": health.window.pid,
                    "window_id": health.window.window_id,
                    "app_name": health.window.app_name,
                    "title": health.window.title,
                }
                if health.window
                else None,
            }

        if name == "relay_list_sessions":
            limit = int(args.get("limit", 15))
            cwd_filter = args.get("cwd_filter")
            sessions = self.watcher.list_sessions(limit=limit, cwd_filter=cwd_filter)
            return {
                "count": len(sessions),
                "sessions": [
                    {
                        "thread_id": s.thread_id,
                        "cwd": s.cwd,
                        "title": s.title,
                        "size_bytes": s.size_bytes,
                        "rollout_path": str(s.rollout_path),
                    }
                    for s in sessions
                ],
            }

        if name == "relay_send_and_wait":
            runner = RelayRunner(self._get_driver(), self.watcher, self.config)
            outcome = runner.send_and_wait(
                str(args["prompt"]),
                thread_id=args.get("thread_id"),
                title_hint=args.get("title_hint"),
                timeout_sec=float(args.get("timeout_sec", self.config.default_step_timeout_sec)),
                start_ack_timeout_sec=float(
                    args.get("start_ack_timeout_sec", self.config.start_ack_timeout_sec)
                ),
            )
            return {
                "status": outcome.status,
                "thread_id": outcome.thread_id,
                "turn_id": outcome.turn_id,
                "duration_ms": outcome.duration_ms,
                "elapsed_wall_sec": round(outcome.elapsed_wall_sec, 3),
                "tool_calls_count": outcome.tool_calls_count,
                "last_agent_message": outcome.last_agent_message,
                "abort_reason": outcome.abort_reason,
            }

        if name == "relay_run_plan":
            plan = load_plan(str(args["plan_path"]))
            runner = RelayRunner(self._get_driver(), self.watcher, self.config)
            resume_path = Path(args["resume_from"]) if args.get("resume_from") else None
            summary = runner.run_plan(
                plan,
                resume_from=resume_path,
                thread_id=args.get("thread_id"),
            )
            return {
                "run_id": summary.run_id,
                "status": summary.status,
                "passed_steps": summary.passed_steps,
                "failed_steps": summary.failed_steps,
                "total_steps": summary.total_steps,
                "thread_id": summary.thread_id,
                "checkpoint_path": str(summary.checkpoint_path),
                "report_path": str(summary.report_path),
            }

        if name == "relay_status":
            state = load_checkpoint(Path(str(args["checkpoint_path"])))
            return state.to_dict()

        raise ValueError(f"Unknown tool: {name}")

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "codex-relay", "version": __version__},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            try:
                payload = self.call_tool(str(tool_name), dict(arguments))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                        "structuredContent": payload,
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self) -> int:
        try:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except ValueError:
                    continue
                resp = self.handle_request(req)
                if resp is not None:
                    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
            return 0
        finally:
            if self._driver is not None:
                self._driver.close()
