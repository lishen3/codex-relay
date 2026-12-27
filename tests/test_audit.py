"""Unit tests for objective post-round AuditBundle collection."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from codex_relay.audit import AuditCheckSpec, collect_audit_bundle, save_audit_bundle
from codex_relay.state import AttemptRecord, CheckpointState, StepRecord, save_checkpoint


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, stdout=subprocess.PIPE)


def test_collect_audit_bundle_git_checks_and_checkpoint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "app.py").write_text("def greet(name='world'):\n    return f'hello {name}'\n", encoding="utf-8")
    (repo / "extra.txt").write_text("note\n", encoding="utf-8")

    cp_path = tmp_path / "relay_test.checkpoint.json"
    state = CheckpointState(
        run_id="relay_test",
        plan_name="demo",
        plan_path=None,
        driver_name="mock",
        thread_id="tid-1",
        status="completed",
        steps={
            "s1": StepRecord(
                step_id="s1",
                title="Implement greet",
                status="passed",
                attempts=[AttemptRecord(attempt=1, prompt_preview="do s1", turn_status="completed", reply_excerpt="Done s1")],
            )
        },
    )
    save_checkpoint(state, cp_path)

    py = sys.executable
    bundle = collect_audit_bundle(
        repo,
        checks=[
            AuditCheckSpec(name="unit", cmd=f'"{py}" -c "print(\'ok\')"', required=True),
            {"name": "optional-lint", "cmd": f'"{py}" -c "import sys; sys.exit(1)"', "required": False},
        ],
        checkpoint_path=cp_path,
    )

    assert bundle.is_git_repo is True
    assert "app.py" in bundle.changed_files
    assert "extra.txt" in bundle.changed_files
    assert bundle.git_diff_check_passed is True
    assert "hello" in bundle.git_diff_excerpt
    assert len(bundle.checks) == 2
    assert bundle.checks[0].passed is True
    assert bundle.checks[1].passed is False
    # Optional failing check must not fail all_required_checks_passed
    assert bundle.all_required_checks_passed is True
    assert bundle.checkpoint_summary is not None
    assert bundle.checkpoint_summary["passed_steps"] == 1

    json_path, md_path = save_audit_bundle(bundle, tmp_path / "audits", prefix="round_01")
    assert json_path.is_file() and md_path.is_file()
    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded["audit_id"] == bundle.audit_id
    assert "round_01" in json_path.name
    assert "Audit Bundle" in md_path.read_text(encoding="utf-8")


def test_collect_audit_bundle_non_git_and_required_failure(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    py = sys.executable
    bundle = collect_audit_bundle(
        plain,
        checks=[f'"{py}" -c "import sys; print(\'boom\', file=sys.stderr); sys.exit(2)"'],
    )
    assert bundle.is_git_repo is False
    assert bundle.all_required_checks_passed is False
    assert bundle.checks[0].exit_code == 2
    assert "boom" in bundle.checks[0].output_excerpt
