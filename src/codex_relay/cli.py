"""Command-line interface for codex-relay."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from codex_relay import __version__
from codex_relay.audit import collect_audit_bundle, save_audit_bundle
from codex_relay.config import RelayConfig
from codex_relay.drivers.factory import create_desktop_driver, resolve_platform
from codex_relay.iteration import (
    load_iteration,
    prepare_judge_brief_for_session,
    run_cli_iteration_loop,
)
from codex_relay.mcp_server import RelayMcpServer
from codex_relay.plan import load_plan
from codex_relay.runner import RelayRunner
from codex_relay.state import load_checkpoint
from codex_relay.watcher import RolloutWatcher


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-relay",
        description="Real-time visible desktop relay orchestrator for Codex Desktop.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--codex-home", type=Path, default=None, help="Override ~/.codex path.")
    parser.add_argument("--cua-bin", default="cua-driver", help="Path or binary name for cua-driver.")
    parser.add_argument(
        "--platform",
        choices=("auto", "linux", "windows"),
        default=None,
        help="Explicitly select platform driver ('linux' or 'windows'); defaults to auto-detect.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Verify cua-driver health, Codex sessions dir, and visible window.")

    p_sess = sub.add_parser("sessions", help="List recent local Codex rollout sessions.")
    p_sess.add_argument("--limit", type=int, default=15)
    p_sess.add_argument("--cwd", default=None, help="Filter sessions by exact working directory.")
    p_sess.add_argument("--json", action="store_true", dest="as_json")

    p_send = sub.add_parser("send", help="Send one prompt visibly to Codex Desktop and wait for completion.")
    p_send.add_argument("prompt", help="Prompt text to send into the active Codex window.")
    p_send.add_argument("--thread-id", default=None, help="Bind rollout monitoring to a specific thread_id.")
    p_send.add_argument("--window-hint", default=None, help="Optional title/app substring hint.")
    p_send.add_argument("--timeout", type=float, default=1800.0)
    p_send.add_argument("--start-ack-timeout", type=float, default=45.0)
    p_send.add_argument("--json", action="store_true", dest="as_json")

    p_run = sub.add_parser("run", help="Run a multi-step YAML/JSON plan visibly in Codex Desktop.")
    p_run.add_argument("plan", type=Path, help="Path to YAML or JSON plan file.")
    p_run.add_argument("--thread-id", default=None)
    p_run.add_argument("--resume", type=Path, default=None, help="Resume from an existing checkpoint JSON.")
    p_run.add_argument("--state-dir", type=Path, default=None, help="Directory for checkpoints and reports.")
    p_run.add_argument("--json", action="store_true", dest="as_json")

    p_watch = sub.add_parser("watch", help="Watch the next Codex turn completion in rollout logs (read-only).")
    p_watch.add_argument("--thread-id", default=None)
    p_watch.add_argument("--timeout", type=float, default=1800.0)
    p_watch.add_argument("--start-ack-timeout", type=float, default=300.0)

    p_status = sub.add_parser("status", help="Inspect a checkpoint JSON file.")
    p_status.add_argument("checkpoint", type=Path)

    p_audit = sub.add_parser(
        "audit",
        help="Collect an objective workspace audit bundle (git diff, checks, checkpoint).",
    )
    p_audit.add_argument("--cwd", type=Path, default=Path.cwd(), help="Target repository directory.")
    p_audit.add_argument(
        "--check",
        action="append",
        default=[],
        help="Verification command to run (repeatable).",
    )
    p_audit.add_argument("--checkpoint", type=Path, default=None, help="Optional checkpoint JSON to summarize.")
    p_audit.add_argument(
        "--artifact",
        action="append",
        default=[],
        help="Attach runtime/visual evidence artifact path (screenshot, FPS log, etc.; repeatable).",
    )
    p_audit.add_argument("--base-ref", default=None, help="Optional git base ref for diff comparison.")
    p_audit.add_argument("--out-dir", type=Path, default=None, help="Output directory for audit JSON/MD.")
    p_audit.add_argument("--json", action="store_true", dest="as_json")

    p_judge = sub.add_parser(
        "judge-brief",
        help="Generate a zero-context prompt package for a fresh ephemeral acceptance judge.",
    )
    p_judge.add_argument("session", type=Path, help="Path to iteration session JSON.")
    p_judge.add_argument("--audit-json", type=Path, default=None)
    p_judge.add_argument("--audit-md", type=Path, default=None)
    p_judge.add_argument("--artifact", action="append", default=[])
    p_judge.add_argument("--json", action="store_true", dest="as_json")

    p_iter = sub.add_parser(
        "iterate",
        help="Run a multi-round Execute -> Audit -> External Review -> Re-Plan loop, or inspect an iteration session.",
    )
    p_iter.add_argument("--status", type=Path, default=None, help="Inspect an existing iteration session JSON.")
    p_iter.add_argument("--goal", default=None, help="High-level goal description.")
    p_iter.add_argument("--plan", type=Path, default=None, help="Initial round-1 YAML/JSON plan.")
    p_iter.add_argument(
        "--review-cmd",
        default=None,
        help="External reviewer command template using {audit_json}, {review_out}, {next_plan_out}.",
    )
    p_iter.add_argument("--cwd", type=Path, default=Path.cwd())
    p_iter.add_argument("--check", action="append", default=[], help="Audit check command (repeatable).")
    p_iter.add_argument("--criteria", action="append", default=[], help="Acceptance criterion (repeatable).")
    p_iter.add_argument("--target-score", type=float, default=85.0)
    p_iter.add_argument("--max-rounds", type=int, default=4)
    p_iter.add_argument("--min-score-delta", type=float, default=3.0)
    p_iter.add_argument("--stagnation-limit", type=int, default=2)
    p_iter.add_argument("--thread-id", default=None)
    p_iter.add_argument("--state-dir", type=Path, default=None)
    p_iter.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("mcp", help="Run codex-relay as a stdio MCP server.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    config = RelayConfig(cua_driver_bin=args.cua_bin)
    if args.codex_home is not None:
        config.codex_home = args.codex_home.expanduser()
    if args.platform is not None:
        config.platform_mode = args.platform

    watcher = RolloutWatcher(config.codex_home)

    if args.command == "mcp":
        return RelayMcpServer(config).serve_stdio()

    if args.command == "sessions":
        sessions = watcher.list_sessions(limit=args.limit, cwd_filter=args.cwd)
        if args.as_json:
            print(
                json.dumps(
                    [
                        {
                            "thread_id": s.thread_id,
                            "cwd": s.cwd,
                            "title": s.title,
                            "size_bytes": s.size_bytes,
                            "rollout_path": str(s.rollout_path),
                        }
                        for s in sessions
                    ],
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if not sessions:
            print("No Codex sessions found.")
            return 0
        for s in sessions:
            print(f"{s.thread_id}  cwd={s.cwd or '-'}  title={s.title or '-'}")
        return 0

    if args.command == "status":
        state = load_checkpoint(args.checkpoint)
        print(json.dumps(state.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "audit":
        cwd = args.cwd.expanduser().resolve()
        bundle = collect_audit_bundle(
            cwd,
            checks=args.check,
            checkpoint_path=args.checkpoint,
            evidence_artifacts=args.artifact,
            base_ref=args.base_ref,
        )
        out_dir = (
            args.out_dir.expanduser().resolve()
            if args.out_dir
            else config.resolved_state_dir(cwd) / "audits"
        )
        audit_json, audit_md = save_audit_bundle(bundle, out_dir)
        payload = bundle.to_dict()
        payload["audit_json_path"] = str(audit_json)
        payload["audit_md_path"] = str(audit_md)
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(
                f"Audit {bundle.audit_id}: required_checks_passed={bundle.all_required_checks_passed}, "
                f"changed_files={len(bundle.changed_files)}, artifacts={len(bundle.evidence_artifacts)}"
            )
            print(f"JSON:     {audit_json}")
            print(f"Markdown: {audit_md}")
        return 0 if bundle.all_required_checks_passed else 1

    if args.command == "judge-brief":
        payload = prepare_judge_brief_for_session(
            args.session.expanduser().resolve(),
            audit_json_path=args.audit_json,
            audit_md_path=args.audit_md,
            extra_evidence_paths=args.artifact,
        )
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(payload["judge_brief"])
        return 0

    if args.command == "iterate" and args.status is not None:
        session = load_iteration(args.status.expanduser().resolve())
        print(json.dumps(session.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "watch":
        baseline = watcher.snapshot_baseline(thread_id=args.thread_id)
        print(f"Watching Codex rollout logs under {watcher.sessions_dir} ...", file=sys.stderr)
        outcome = watcher.wait_for_turn_completion(
            baseline,
            thread_id=args.thread_id,
            timeout_sec=args.timeout,
            start_ack_timeout_sec=args.start_ack_timeout,
            poll_interval_sec=config.poll_interval_sec,
        )
        print(
            json.dumps(
                {
                    "status": outcome.status,
                    "thread_id": outcome.thread_id,
                    "turn_id": outcome.turn_id,
                    "duration_ms": outcome.duration_ms,
                    "tool_calls_count": outcome.tool_calls_count,
                    "last_agent_message": outcome.last_agent_message,
                    "abort_reason": outcome.abort_reason,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if outcome.status == "completed" else 1

    with create_desktop_driver(config) as driver:
        if args.command == "doctor":
            health = driver.health_check()
            payload = {
                "ok": health.ok and config.sessions_dir.is_dir(),
                "platform": resolve_platform(config.platform_mode),
                "driver": health.driver_name,
                "driver_message": health.message,
                "codex_home": str(config.codex_home),
                "sessions_dir_exists": config.sessions_dir.is_dir(),
                "window": {
                    "pid": health.window.pid,
                    "window_id": health.window.window_id,
                    "app_name": health.window.app_name,
                    "title": health.window.title,
                }
                if health.window
                else None,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if payload["ok"] and payload["window"] is not None else 1

        runner = RelayRunner(driver, watcher, config, on_log=lambda m: print(m, file=sys.stderr))

        if args.command == "send":
            outcome = runner.send_and_wait(
                args.prompt,
                thread_id=args.thread_id,
                title_hint=args.window_hint,
                timeout_sec=args.timeout,
                start_ack_timeout_sec=args.start_ack_timeout,
            )
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "status": outcome.status,
                            "thread_id": outcome.thread_id,
                            "turn_id": outcome.turn_id,
                            "duration_ms": outcome.duration_ms,
                            "elapsed_wall_sec": round(outcome.elapsed_wall_sec, 3),
                            "tool_calls_count": outcome.tool_calls_count,
                            "last_agent_message": outcome.last_agent_message,
                            "abort_reason": outcome.abort_reason,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"Status: {outcome.status} (thread={outcome.thread_id}, turn={outcome.turn_id})")
                if outcome.last_agent_message:
                    print("\n--- Codex Reply ---")
                    print(outcome.last_agent_message)
            return 0 if outcome.status == "completed" else 1

        if args.command == "run":
            plan = load_plan(args.plan)
            summary = runner.run_plan(
                plan,
                resume_from=args.resume,
                thread_id=args.thread_id,
                state_dir=args.state_dir,
            )
            payload = {
                "run_id": summary.run_id,
                "status": summary.status,
                "passed_steps": summary.passed_steps,
                "failed_steps": summary.failed_steps,
                "total_steps": summary.total_steps,
                "thread_id": summary.thread_id,
                "checkpoint_path": str(summary.checkpoint_path),
                "report_path": str(summary.report_path),
            }
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Run {summary.run_id}: {summary.status} "
                    f"({summary.passed_steps}/{summary.total_steps} passed)"
                )
                print(f"Checkpoint: {summary.checkpoint_path}")
                print(f"Report:     {summary.report_path}")
            return 0 if summary.status == "completed" else 1

        if args.command == "iterate":
            if not args.goal or args.plan is None or not args.review_cmd:
                parser.error("iterate requires --goal, --plan, and --review-cmd (or use --status <session.json>).")
            cwd = args.cwd.expanduser().resolve()
            state_dir = (
                args.state_dir.expanduser().resolve()
                if args.state_dir
                else config.resolved_state_dir(cwd)
            )
            result = run_cli_iteration_loop(
                runner,
                goal=args.goal,
                initial_plan_path=args.plan,
                review_cmd=args.review_cmd,
                cwd=cwd,
                state_dir=state_dir,
                audit_checks=args.check,
                acceptance_criteria=args.criteria,
                target_score=args.target_score,
                max_rounds=args.max_rounds,
                min_score_delta=args.min_score_delta,
                stagnation_limit=args.stagnation_limit,
                thread_id=args.thread_id,
            )
            if args.as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Iteration {result['iteration_id']}: status={result['status']}, "
                    f"rounds={result['rounds_completed']}, final_score={result['final_score']}"
                )
                print(f"Session: {result['session_path']}")
                print(f"Report:  {result['report_path']}")
            return 0 if result["status"] == "accepted" else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
