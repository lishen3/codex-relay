"""codex-relay: Real-time visible desktop relay orchestrator for Codex."""
from __future__ import annotations

__version__ = "0.2.0"

from codex_relay.audit import AuditBundle, AuditCheckResult, AuditCheckSpec, collect_audit_bundle
from codex_relay.config import RelayConfig
from codex_relay.iteration import (
    IterationSession,
    ReviewDecision,
    RoundRecord,
    create_iteration,
    load_iteration,
    record_round_review,
)
from codex_relay.plan import PlanStep, RelayPlan, load_plan
from codex_relay.runner import RelayRunner, RunSummary
from codex_relay.watcher import RolloutWatcher, SessionInfo, TurnOutcome

__all__ = [
    "__version__",
    "AuditBundle",
    "AuditCheckResult",
    "AuditCheckSpec",
    "IterationSession",
    "PlanStep",
    "RelayConfig",
    "RelayPlan",
    "RelayRunner",
    "ReviewDecision",
    "RolloutWatcher",
    "RoundRecord",
    "RunSummary",
    "SessionInfo",
    "TurnOutcome",
    "collect_audit_bundle",
    "create_iteration",
    "load_iteration",
    "load_plan",
    "record_round_review",
]
