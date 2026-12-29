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
from codex_relay.night_mode import NightModeConfig
from codex_relay.notifier import NotificationConfig, NotificationEvent, Notifier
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
    p_run.add_argument("--night-mode", action="store_true", help="Enable unattended night mode guardrails.")
    p_run.add_argument("--stop-at", default=None, help="Night-mode wall-clock cutoff (local HH:MM, e.g. 08:00).")
    p_run.add_argument("--max-hours", type=float, default=None, help="Night-mode maximum runtime hours.")
    p_run.add_argument("--max-quota-wait", type=float, default=None, help="Max hours to wait for quota reset.")
    p_run.add_argument("--no-git-branch-guard", action="store_true", help="Disable auto-branching off main/master.")
    p_run.add_argument("--feishu-webhook", default=None, help="Feishu robot webhook URL (or CODEX_RELAY_FEISHU_WEBHOOK).")
    p_run.add_argument("--wecom-webhook", default=None, help="WeCom robot webhook URL (or CODEX_RELAY_WECOM_WEBHOOK).")
    p_run.add_argument("--serverchan-key", default=None, help="ServerChan SendKey for personal WeChat push.")
    p_run.add_argument("--webhook", default=None, help="Generic JSON webhook URL.")
    p_run.add_argument("--json", action="store_true", dest="as_json")

    p_quota = sub.add_parser("quota", help="Show latest local Codex rate-limit usage and reset countdown.")
    p_quota.add_argument("--thread-id", default=None, help="Optional thread_id to inspect.")
    p_quota.add_argument("--json", action="store_true", dest="as_json")

    p_ntest = sub.add_parser("notify-test", help="Send a test mobile/webhook notification.")
    p_ntest.add_argument("--feishu-webhook", default=None)
    p_ntest.add_argument("--feishu-secret", default=None)
    p_ntest.add_argument("--wecom-webhook", default=None)
    p_ntest.add_argument("--serverchan-key", default=None)
    p_ntest.add_argument("--telegram-token", default=None)
    p_ntest.add_argument("--telegram-chat-id", default=None)
    p_ntest.add_argument("--dingtalk-webhook", default=None)
    p_ntest.add_argument("--webhook", default=None)
    p_ntest.add_argument("--json", action="store_true", dest="as_json")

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
    p_iter.add_argument("--desired-outcome", default="", help="Desired final outcome description.")
    p_iter.add_argument("--milestone", action="append", default=[], help="Milestone item (repeatable).")
    p_iter.add_argument("--autonomous", action="store_true", help="Enable unattended multi-round autopilot mode.")
    p_iter.add_argument("--min-rounds", type=int, default=1)
    p_iter.add_argument("--check", action="append", default=[], help="Audit check command (repeatable).")
    p_iter.add_argument("--criteria", action="append", default=[], help="Acceptance criterion (repeatable).")
    p_iter.add_argument("--target-score", type=float, default=85.0)
    p_iter.add_argument("--max-rounds", type=int, default=4)
    p_iter.add_argument("--min-score-delta", type=float, default=3.0)
    p_iter.add_argument("--stagnation-limit", type=int, default=2)
    p_iter.add_argument("--stop-at", default=None, help="Overnight wall-clock cutoff (local HH:MM).")
    p_iter.add_argument("--max-hours", type=float, default=None, help="Overnight max runtime hours.")
    p_iter.add_argument("--reject-major-blind", action="store_true", help="Also veto accept on major blind issues.")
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

    if args.command == "quota":
        snap = watcher.read_latest_quota(thread_id=args.thread_id)
        if snap is None:
            payload = {"found": False, "message": "No rate_limits events found in local Codex sessions."}
            print(json.dumps(payload, ensure_ascii=False, indent=2) if args.as_json else payload["message"])
            return 1
        payload = {"found": True, **snap.to_dict()}
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Codex Quota ({snap.limit_id or 'codex'}): {snap.summary_text()}")
            if snap.primary and snap.primary.resets_at_iso():
                print(f"Primary resets at:   {snap.primary.resets_at_iso()}")
            if snap.secondary and snap.secondary.resets_at_iso():
                print(f"Secondary resets at: {snap.secondary.resets_at_iso()}")
        return 0

    if args.command == "notify-test":
        ncfg = NotificationConfig.from_dict(
            {
                "feishu_webhook": args.feishu_webhook,
                "feishu_secret": args.feishu_secret,
                "wecom_webhook": args.wecom_webhook,
                "serverchan_key": args.serverchan_key,
                "telegram_bot_token": args.telegram_token,
                "telegram_chat_id": args.telegram_chat_id,
                "dingtalk_webhook": args.dingtalk_webhook,
                "generic_webhook": args.webhook,
            },
            use_env=True,
        )
        if not ncfg.has_any_channel():
            msg = "No notification channels configured. Pass --feishu-webhook / --wecom-webhook / --serverchan-key or set CODEX_RELAY_* env vars."
            print(msg, file=sys.stderr)
            return 1
        notifier = Notifier(ncfg, on_log=lambda m: print(m, file=sys.stderr))
        results = notifier.notify(
            NotificationEvent(
                event_type="test",
                level="info",
                title="Codex Relay 测试通知",
                plan_name="notify-test",
                progress="测试连接正常",
                summary="这是一条来自 codex-relay v0.5.0 的手机推送连通性测试消息。",
                details={"已配置通道": ", ".join(ncfg.configured_channels())},
            )
        )
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0 if results and all(r.get("ok") for r in results.values()) else 1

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
            nm = plan.night_mode
            if (
                args.night_mode
                or args.stop_at is not None
                or args.max_hours is not None
                or args.max_quota_wait is not None
                or args.no_git_branch_guard
            ):
                nm = NightModeConfig(
                    enabled=True if (args.night_mode or args.stop_at or args.max_hours) else nm.enabled,
                    stop_at=args.stop_at if args.stop_at is not None else nm.stop_at,
                    max_runtime_hours=args.max_hours if args.max_hours is not None else nm.max_runtime_hours,
                    max_retries_per_step=nm.max_retries_per_step,
                    max_iterations=nm.max_iterations,
                    max_quota_wait_hours=(
                        args.max_quota_wait if args.max_quota_wait is not None else nm.max_quota_wait_hours
                    ),
                    quota_resume_buffer_sec=nm.quota_resume_buffer_sec,
                    pause_on_approval=nm.pause_on_approval,
                    pause_on_budget_limit=nm.pause_on_budget_limit,
                    pause_at_used_percent=nm.pause_at_used_percent,
                    git_branch_guard=False if args.no_git_branch_guard else nm.git_branch_guard,
                    protected_branches=nm.protected_branches,
                    branch_prefix=nm.branch_prefix,
                    generate_morning_report=nm.generate_morning_report,
                    transient_max_retries=nm.transient_max_retries,
                    transient_backoff_base_sec=nm.transient_backoff_base_sec,
                    ui_poll_interval_sec=nm.ui_poll_interval_sec,
                )

            ncfg = NotificationConfig.from_dict(
                {
                    "feishu_webhook": args.feishu_webhook or plan.notifications.feishu_webhook,
                    "feishu_secret": plan.notifications.feishu_secret,
                    "wecom_webhook": args.wecom_webhook or plan.notifications.wecom_webhook,
                    "serverchan_key": args.serverchan_key or plan.notifications.serverchan_key,
                    "telegram_bot_token": plan.notifications.telegram_bot_token,
                    "telegram_chat_id": plan.notifications.telegram_chat_id,
                    "dingtalk_webhook": plan.notifications.dingtalk_webhook,
                    "generic_webhook": args.webhook or plan.notifications.generic_webhook,
                    "events": list(plan.notifications.events),
                    "timeout_sec": plan.notifications.timeout_sec,
                },
                use_env=True,
            )
            notifier = Notifier(ncfg, on_log=lambda m: print(m, file=sys.stderr)) if ncfg.has_any_channel() else None

            summary = runner.run_plan(
                plan,
                resume_from=args.resume,
                thread_id=args.thread_id,
                state_dir=args.state_dir,
                night_mode=nm,
                notifier=notifier,
            )
            payload = {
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
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Run {summary.run_id}: {summary.status} "
                    f"({summary.passed_steps}/{summary.total_steps} passed)"
                )
                if summary.git_branch:
                    print(f"Git Branch: {summary.git_branch}")
                if summary.pause_reason:
                    print(f"Reason:     {summary.pause_reason}")
                print(f"Checkpoint: {summary.checkpoint_path}")
                print(f"Report:     {summary.report_path}")
                if summary.morning_report_path:
                    print(f"Morning:    {summary.morning_report_path}")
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
                desired_outcome=args.desired_outcome,
                milestones=args.milestone,
                acceptance_criteria=args.criteria,
                autonomous_mode=args.autonomous,
                min_rounds=args.min_rounds,
                target_score=args.target_score,
                max_rounds=args.max_rounds,
                min_score_delta=args.min_score_delta,
                stagnation_limit=args.stagnation_limit,
                stop_at=args.stop_at,
                max_runtime_hours=args.max_hours,
                reject_major_blind_issues=args.reject_major_blind,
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
