"""Zero-dependency stdio MCP server exposing codex-relay tools to orchestrator agents."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from codex_relay import __version__
from codex_relay.audit import collect_audit_bundle, save_audit_bundle
from codex_relay.config import RelayConfig
from codex_relay.drivers.base import RelayDriver
from codex_relay.drivers.factory import create_desktop_driver, resolve_platform
from codex_relay.iteration import (
    create_iteration,
    load_iteration,
    prepare_judge_brief_for_session,
    record_round_review,
)
from codex_relay.night_mode import NightModeConfig
from codex_relay.notifier import NotificationConfig, Notifier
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
                "cwd_hint": {"type": "string"},
                "timeout_sec": {"type": "number", "minimum": 5, "default": 1800},
                "start_ack_timeout_sec": {"type": "number", "minimum": 2, "default": 45},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_quota",
        "description": "Read the latest native Codex rate-limit usage percentage and exact reset timestamp from local rollout logs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_run_plan",
        "description": "Run a multi-step YAML/JSON plan visibly inside Codex Desktop with local verification, auto-rework, night mode, quota auto-resume, and mobile notifications.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan_path": {"type": "string", "minLength": 1},
                "thread_id": {"type": "string"},
                "resume_from": {"type": "string"},
                "night_mode": {
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "stop_at": {"type": "string"},
                        "max_runtime_hours": {"type": "number", "minimum": 0.1},
                        "max_retries_per_step": {"type": "integer", "minimum": 0},
                        "max_quota_wait_hours": {"type": "number", "minimum": 0},
                        "quota_resume_buffer_sec": {"type": "number", "minimum": 0},
                        "pause_on_approval": {"type": "boolean"},
                        "pause_on_budget_limit": {"type": "boolean"},
                        "pause_at_used_percent": {"type": "number", "minimum": 1, "maximum": 100},
                        "git_branch_guard": {"type": "boolean"},
                        "generate_morning_report": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                "notifications": {
                    "type": "object",
                    "properties": {
                        "feishu_webhook": {"type": "string"},
                        "feishu_secret": {"type": "string"},
                        "wecom_webhook": {"type": "string"},
                        "serverchan_key": {"type": "string"},
                        "telegram_bot_token": {"type": "string"},
                        "telegram_chat_id": {"type": "string"},
                        "dingtalk_webhook": {"type": "string"},
                        "generic_webhook": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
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
    {
        "name": "relay_iteration_init",
        "description": (
            "Initialize a persistent multi-round autonomous review & re-plan session with "
            "user-perspective acceptance criteria, fresh ephemeral judge enforcement, target_score, "
            "max_rounds, and stagnation guardrails."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "minLength": 1},
                "cwd": {"type": "string", "minLength": 1},
                "desired_outcome": {"type": "string"},
                "milestones": {"type": "array", "items": {"type": "string"}},
                "acceptance_criteria": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "category": {
                                        "type": "string",
                                        "enum": ["ui", "ux", "performance", "functionality", "reliability", "docs"],
                                    },
                                    "description": {"type": "string", "minLength": 1},
                                    "verification_hint": {"type": "string"},
                                    "must_pass": {"type": "boolean", "default": True},
                                },
                                "required": ["description"],
                                "additionalProperties": False,
                            },
                        ]
                    },
                },
                "require_fresh_judge": {"type": "boolean", "default": True},
                "autonomous_mode": {"type": "boolean", "default": False},
                "min_rounds": {"type": "integer", "minimum": 1, "maximum": 30, "default": 1},
                "target_score": {"type": "number", "minimum": 0, "maximum": 100, "default": 85},
                "max_rounds": {"type": "integer", "minimum": 1, "maximum": 50, "default": 4},
                "min_score_delta": {"type": "number", "minimum": 0, "default": 3},
                "stagnation_limit": {"type": "integer", "minimum": 0, "maximum": 10, "default": 2},
                "stop_at": {"type": "string"},
                "max_runtime_hours": {"type": "number", "minimum": 0.1},
                "reject_major_blind_issues": {"type": "boolean", "default": False},
                "notify_each_round": {"type": "boolean", "default": True},
                "thread_id": {"type": "string"},
                "state_dir": {"type": "string"},
            },
            "required": ["goal", "cwd"],
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_audit_run",
        "description": (
            "Collect an objective post-round audit bundle (git status/diff, local verification "
            "checks, optional checkpoint summary, and visual/runtime evidence artifacts) and "
            "persist JSON + Markdown review sheets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "minLength": 1},
                "checks": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "cmd": {"type": "string", "minLength": 1},
                                    "required": {"type": "boolean", "default": True},
                                    "timeout_sec": {"type": "number", "minimum": 1, "default": 300},
                                    "cwd": {"type": "string"},
                                },
                                "required": ["cmd"],
                                "additionalProperties": False,
                            },
                        ]
                    },
                },
                "checkpoint_path": {"type": "string"},
                "evidence_artifacts": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string", "minLength": 1},
                                    "kind": {"type": "string"},
                                    "description": {"type": "string"},
                                },
                                "required": ["path"],
                                "additionalProperties": False,
                            },
                        ]
                    },
                },
                "base_ref": {"type": "string"},
                "max_diff_chars": {"type": "integer", "minimum": 0, "default": 16000},
                "output_dir": {"type": "string"},
                "prefix": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["cwd"],
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_prepare_judge_brief",
        "description": (
            "Generate a zero-development-history prompt package for a fresh, ephemeral, "
            "independent acceptance judge (Phase A blind problem discovery + Phase B user-perspective "
            "rubric + Phase C prior failed-item regression check)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_path": {"type": "string", "minLength": 1},
                "audit_json_path": {"type": "string"},
                "audit_md_path": {"type": "string"},
                "extra_evidence_paths": {"type": "array", "items": {"type": "string"}},
                "save_brief": {"type": "boolean", "default": True},
            },
            "required": ["session_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_record_review",
        "description": (
            "Record a fresh judge's or orchestrator's completion score (0-100), blind issues, "
            "per-criterion judgments, gaps, and verdict (accept/replan/escalate); enforces 6 "
            "acceptance & anti-loop guardrails (including ephemeral judge uniqueness)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_path": {"type": "string", "minLength": 1},
                "score": {"type": "number", "minimum": 0, "maximum": 100},
                "verdict": {"type": "string", "enum": ["accept", "replan", "escalate"]},
                "summary": {"type": "string"},
                "judge_mode": {
                    "type": "string",
                    "enum": ["fresh_ephemeral", "orchestrator", "external_cmd"],
                    "default": "orchestrator",
                },
                "judge_session_id": {"type": "string"},
                "blind_issues": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                                    "area": {"type": "string"},
                                    "description": {"type": "string", "minLength": 1},
                                    "location": {"type": "string"},
                                },
                                "required": ["description"],
                                "additionalProperties": False,
                            },
                        ]
                    },
                },
                "criterion_judgments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "criterion_id": {"type": "string", "minLength": 1},
                            "status": {"type": "string", "enum": ["pass", "fail", "blocked"]},
                            "evidence": {"type": "string"},
                            "issue": {"type": "string"},
                        },
                        "required": ["criterion_id", "status"],
                        "additionalProperties": False,
                    },
                },
                "met_criteria": {"type": "array", "items": {"type": "string"}},
                "completed_milestones": {"type": "array", "items": {"type": "string"}},
                "gaps": {"type": "array", "items": {"type": "string"}},
                "next_plan_rationale": {"type": "string"},
                "plan_path": {"type": "string"},
                "checkpoint_path": {"type": "string"},
                "audit_json_path": {"type": "string"},
                "audit_md_path": {"type": "string"},
                "required_checks_passed": {"type": "boolean"},
                "changed_files_count": {"type": "integer", "minimum": 0},
                "thread_id": {"type": "string"},
            },
            "required": ["session_path", "score", "verdict"],
            "additionalProperties": False,
        },
    },
    {
        "name": "relay_iteration_status",
        "description": "Read a persistent multi-round iteration session file and return its full evolution history.",
        "inputSchema": {
            "type": "object",
            "properties": {"session_path": {"type": "string", "minLength": 1}},
            "required": ["session_path"],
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
        self._driver_factory = driver_factory or (lambda: create_desktop_driver(self.config))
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
                "platform": resolve_platform(self.config.platform_mode),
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
                cwd_hint=args.get("cwd_hint"),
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

        if name == "relay_quota":
            snap = self.watcher.read_latest_quota(thread_id=args.get("thread_id"))
            if snap is None:
                return {"found": False, "message": "No rate_limits events found in local Codex rollout logs."}
            return {"found": True, **snap.to_dict()}

        if name == "relay_run_plan":
            plan = load_plan(str(args["plan_path"]))
            runner = RelayRunner(self._get_driver(), self.watcher, self.config)
            resume_path = Path(args["resume_from"]) if args.get("resume_from") else None
            nm_override = (
                NightModeConfig.from_dict(args["night_mode"])
                if isinstance(args.get("night_mode"), dict)
                else None
            )
            notifier_override = (
                Notifier(NotificationConfig.from_dict(args["notifications"], use_env=True))
                if isinstance(args.get("notifications"), dict)
                else None
            )
            summary = runner.run_plan(
                plan,
                resume_from=resume_path,
                thread_id=args.get("thread_id"),
                night_mode=nm_override,
                notifier=notifier_override,
            )
            return {
                "run_id": summary.run_id,
                "status": summary.status,
                "passed_steps": summary.passed_steps,
                "failed_steps": summary.failed_steps,
                "total_steps": summary.total_steps,
                "thread_id": summary.thread_id,
                "git_branch": summary.git_branch,
                "quota_waits_count": summary.quota_waits_count,
                "pause_reason": summary.pause_reason,
                "checkpoint_path": str(summary.checkpoint_path),
                "report_path": str(summary.report_path),
                "morning_report_path": str(summary.morning_report_path) if summary.morning_report_path else None,
            }

        if name == "relay_status":
            state = load_checkpoint(Path(str(args["checkpoint_path"])))
            return state.to_dict()

        if name == "relay_iteration_init":
            cwd = Path(str(args["cwd"])).expanduser().resolve()
            state_dir = (
                Path(str(args["state_dir"])).expanduser().resolve()
                if args.get("state_dir")
                else self.config.resolved_state_dir(cwd)
            )
            session, session_path, report_path = create_iteration(
                goal=str(args["goal"]),
                cwd=cwd,
                state_dir=state_dir,
                desired_outcome=str(args.get("desired_outcome") or ""),
                milestones=args.get("milestones"),
                acceptance_criteria=args.get("acceptance_criteria"),
                require_fresh_judge=bool(args.get("require_fresh_judge", True)),
                autonomous_mode=bool(args.get("autonomous_mode", False)),
                min_rounds=int(args.get("min_rounds", 1)),
                target_score=float(args.get("target_score", 85.0)),
                max_rounds=int(args.get("max_rounds", 4)),
                min_score_delta=float(args.get("min_score_delta", 3.0)),
                stagnation_limit=int(args.get("stagnation_limit", 2)),
                stop_at=args.get("stop_at"),
                max_runtime_hours=float(args["max_runtime_hours"])
                if args.get("max_runtime_hours") is not None
                else None,
                reject_major_blind_issues=bool(args.get("reject_major_blind_issues", False)),
                notify_each_round=bool(args.get("notify_each_round", True)),
                thread_id=args.get("thread_id"),
            )
            return {
                "iteration_id": session.iteration_id,
                "status": session.status,
                "goal": session.goal,
                "desired_outcome": session.desired_outcome,
                "milestones": session.milestones,
                "cwd": session.cwd,
                "require_fresh_judge": session.require_fresh_judge,
                "autonomous_mode": session.autonomous_mode,
                "min_rounds": session.min_rounds,
                "criteria_count": len(session.structured_criteria),
                "target_score": session.target_score,
                "max_rounds": session.max_rounds,
                "min_score_delta": session.min_score_delta,
                "stagnation_limit": session.stagnation_limit,
                "deadline_label": session.deadline_label,
                "reject_major_blind_issues": session.reject_major_blind_issues,
                "notify_each_round": session.notify_each_round,
                "session_path": str(session_path),
                "report_path": str(report_path),
            }

        if name == "relay_audit_run":
            cwd = Path(str(args["cwd"])).expanduser().resolve()
            bundle = collect_audit_bundle(
                cwd,
                checks=args.get("checks"),
                checkpoint_path=args.get("checkpoint_path"),
                evidence_artifacts=args.get("evidence_artifacts"),
                base_ref=args.get("base_ref"),
                max_diff_chars=int(args.get("max_diff_chars", 16000)),
                notes=str(args.get("notes") or ""),
            )
            out_dir = (
                Path(str(args["output_dir"])).expanduser().resolve()
                if args.get("output_dir")
                else self.config.resolved_state_dir(cwd) / "audits"
            )
            audit_json, audit_md = save_audit_bundle(bundle, out_dir, prefix=args.get("prefix"))
            data = bundle.to_dict()
            data["audit_json_path"] = str(audit_json)
            data["audit_md_path"] = str(audit_md)
            return data

        if name == "relay_prepare_judge_brief":
            return prepare_judge_brief_for_session(
                Path(str(args["session_path"])).expanduser().resolve(),
                audit_json_path=args.get("audit_json_path"),
                audit_md_path=args.get("audit_md_path"),
                extra_evidence_paths=args.get("extra_evidence_paths"),
                save_brief=bool(args.get("save_brief", True)),
            )

        if name == "relay_record_review":
            return record_round_review(
                Path(str(args["session_path"])).expanduser().resolve(),
                score=float(args["score"]),
                verdict=str(args["verdict"]),
                summary=str(args.get("summary") or ""),
                met_criteria=args.get("met_criteria"),
                gaps=args.get("gaps"),
                next_plan_rationale=str(args.get("next_plan_rationale") or ""),
                judge_mode=str(args.get("judge_mode") or "orchestrator"),
                judge_session_id=args.get("judge_session_id"),
                blind_issues=args.get("blind_issues"),
                criterion_judgments=args.get("criterion_judgments"),
                completed_milestones=args.get("completed_milestones"),
                plan_path=args.get("plan_path"),
                checkpoint_path=args.get("checkpoint_path"),
                audit_json_path=args.get("audit_json_path"),
                audit_md_path=args.get("audit_md_path"),
                required_checks_passed=args.get("required_checks_passed"),
                changed_files_count=args.get("changed_files_count"),
                thread_id=args.get("thread_id"),
            )

        if name == "relay_iteration_status":
            session = load_iteration(Path(str(args["session_path"])).expanduser().resolve())
            return session.to_dict()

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
