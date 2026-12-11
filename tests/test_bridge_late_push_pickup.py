"""Tests for #1709 increment 2: bridge._finish_pending_pushes.

At the same safe cycle-start boundary as _pickup_staged_promotions (bridge
lock held, HEAD on clean main), a 'push_pending' terminal cycle (increment 1:
a gate-passed cycle whose final push exhausted its transient-error retries)
gets resolved: 'pushed_late' if origin/main is unchanged and the branch still
exists, 'superseded' if origin/main moved, 'abandoned' if the branch is gone.
"""
from __future__ import annotations

import json
from pathlib import Path

from nanobot.runtime import bridge
from nanobot.runtime import demand
from nanobot.runtime import cycle_ledger, intent_journal, phase_checkpoint
from tests.test_bridge_cycle_branch import (
    _commit_file,
    _init_repo,
    _origin_main_sha,
    _run,
)


def _read_ledger_rows(state_dir: Path) -> list[dict]:
    path = state_dir / "ledger" / "cycles.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _stage_push_pending(
    tmp_path: Path, work: Path, cycle_id: str, files_changed: list[str] | None = None,
) -> dict:
    """Set up a cycle branch and a push_pending row matching the real recorder."""
    state_dir = tmp_path / "state"
    setup = bridge._setup_cycle_branch(work, cycle_id)
    assert setup["ok"]
    changed_paths = ["feature.py"] if files_changed is None else files_changed
    for index, path in enumerate(changed_paths):
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        _commit_file(work, path, f"# test content {index}\n", f"feat: change {path}")
    _run(work, "checkout", "main")  # boundary precondition: HEAD on clean main
    cycle_ledger.record_cycle_outcome(
        state_dir, cycle_id, "push_pending", "push_pending", changed_paths, setup["branch"],
        main_sha_before=setup["main_sha"], checkpoint_mode="legacy",
    )
    return {"state_dir": state_dir, "branch": setup["branch"], "main_sha": setup["main_sha"]}


def _enable_test_journal_lock(monkeypatch) -> None:
    import os
    import threading
    from contextlib import contextmanager

    if os.name != "nt":
        return
    locks = {}
    guard = threading.Lock()

    @contextmanager
    def owner_lock(path, *, create=True):
        key = str(path.resolve())
        path.touch(exist_ok=True)
        with guard:
            lock = locks.setdefault(key, threading.Lock())
        with lock:
            yield

    monkeypatch.setattr(intent_journal, "_owner_lock", owner_lock)
    monkeypatch.setattr(intent_journal, "_fsync_directory", lambda _path: None)


def _stage_running_integration(
    tmp_path: Path, staged: dict, cycle_id: str, *, advance_after_post_execution: bool = False,
) -> tuple[str, str]:
    owner = intent_journal.provision_route_parent(staged["state_dir"], "bridge.cycle")
    with intent_journal.bridge_parent_context(staged["state_dir"], owner, route="bridge.cycle"):
        pass
    base = staged["main_sha"]
    repo = staged["state_dir"].parent / "work"
    head = _run(repo, "rev-parse", staged["branch"]).stdout.strip()
    _run(repo, "checkout", staged["branch"])
    phase_checkpoint.begin_phase(
        staged["state_dir"], owner_id=owner, cycle_id=cycle_id, branch=staged["branch"],
        base_sha=base, head_sha=head, phase="post_execution", repo_root=repo,
    )
    phase_checkpoint.complete_phase(
        staged["state_dir"], owner_id=owner, cycle_id=cycle_id, branch=staged["branch"],
        base_sha=base, head_sha=head, phase="post_execution", repo_root=repo,
    )
    post_execution_head = head
    if advance_after_post_execution:
        _commit_file(repo, "repair.py", "repair = True\n", "repair: advance after post execution")
        head = _run(repo, "rev-parse", "HEAD").stdout.strip()
    phase_checkpoint.begin_phase(
        staged["state_dir"], owner_id=owner, cycle_id=cycle_id, branch=staged["branch"],
        base_sha=base, head_sha=head, phase="smoke_gate", repo_root=repo,
    )
    phase_checkpoint.complete_phase(
        staged["state_dir"], owner_id=owner, cycle_id=cycle_id, branch=staged["branch"],
        base_sha=base, head_sha=head, phase="smoke_gate", repo_root=repo,
        smoke_gate_result={"passed": True, "tested_head": head},
    )
    phase_checkpoint.begin_phase(
        staged["state_dir"], owner_id=owner, cycle_id=cycle_id, branch=staged["branch"],
        base_sha=base, head_sha=head, phase="integration", repo_root=repo,
    )
    intent_journal.consume_bridge_cycle_phase(
        staged["state_dir"], owner, cycle_id=cycle_id, phase="post_execution",
        checkpoint_head_sha=post_execution_head, checkpoint_status="complete",
    )
    intent_journal.consume_bridge_cycle_phase(
        staged["state_dir"], owner, cycle_id=cycle_id, phase="smoke_gate",
        checkpoint_head_sha=head, checkpoint_status="complete",
    )
    staged["owner"] = owner
    staged["head"] = head
    staged["post_execution_head"] = post_execution_head
    ledger_path = staged["state_dir"] / "ledger" / "cycles.jsonl"
    rows = _read_ledger_rows(staged["state_dir"])
    for row in rows:
        if row.get("phase") == "outcome" and row.get("cycle_id") == cycle_id and row.get("outcome") == "push_pending":
            row["checkpoint_mode"] = "checkpointed"
            row["checkpoint_owner_id"] = owner
    ledger_path.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows), encoding="utf-8")
    return base, head


def _completed_checkpoint_recovery_worker(
    state_dir: Path, repo: Path, effects_path: Path, source_root: Path,
) -> None:
    """Recover a completed integration checkpoint in a fresh interpreter."""
    import subprocess
    import pytest

    original_run = subprocess.run

    def count_forbidden_effects(args, *a, **kw):
        argv = list(args) if isinstance(args, (list, tuple)) else []
        if any(effect in argv for effect in ("reset", "merge", "push", "checkout")):
            with effects_path.open("a", encoding="utf-8") as handle:
                handle.write(" ".join(str(part) for part in argv) + "\n")
        return original_run(args, *a, **kw)

    patch = pytest.MonkeyPatch()
    _enable_test_journal_lock(patch)
    patch.setattr(subprocess, "run", count_forbidden_effects)
    try:
        assert bridge._finish_pending_pushes(repo, state_dir) == 1
    finally:
        patch.undo()


class TestFinishPendingPushes:
    def test_late_push_carries_service_only_paths_and_does_not_complete_demand(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        service = ["diary/2026-09-25.md", "memory/MEMORY.md"]
        staged = _stage_push_pending(tmp_path, work, "cid-service-late", service)

        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 1
        rows = _read_ledger_rows(staged["state_dir"])
        pushed = [r for r in rows if r.get("phase") == "outcome" and r.get("cycle_id") == "cid-service-late"][-1]
        assert pushed["files_changed"] == service
        assert pushed["delivered"] is False
        assert pushed["delivery_state"] == "known"
        assert pushed["outcome"] == "partial"
        assert pushed["reason"] == "service_only"
        assert (pushed["verdict"], pushed["verdict_reason"]) == ("inconclusive", "service_only")
        from nanobot.runtime import goal_gap_futility
        from datetime import datetime, timezone
        rows_for_futility = []
        for index in range(5):
            cycle = f"failed-{index}"
            ts = f"2026-01-01T00:00:0{index}Z"
            rows_for_futility.extend([
                {"phase": "proposed", "cycle_id": cycle, "demand_id": "goal-service-late", "ts": ts},
                {"phase": "outcome", "cycle_id": cycle, "outcome": "validation_failed", "ts": ts},
            ])
        rows_for_futility.extend([
            {"phase": "proposed", "cycle_id": "cid-service-late", "demand_id": "goal-service-late", "ts": "2026-01-01T00:00:06Z"},
            {**pushed, "ts": "2026-01-01T00:00:06Z"},
            {"phase": "proposed", "cycle_id": "failed-after", "demand_id": "goal-service-late", "ts": "2026-01-01T00:00:07Z"},
            {"phase": "outcome", "cycle_id": "failed-after", "outcome": "validation_failed", "ts": "2026-01-01T00:00:07Z"},
        ])
        assert goal_gap_futility._demand_attempt_count(
            rows_for_futility, "goal-service-late", datetime(2025, 1, 1, tzinfo=timezone.utc),
        ) == 7
        from nanobot.runtime import llm_proposer
        proposed_rows = [
            {"phase": "proposed", "cycle_id": "cid-service-late", "task_title": "service-only regression title"},
        ]
        pushed_for_recent_failures = {**pushed, "outcome": "partial"}
        assert llm_proposer._recent_failed_titles([*proposed_rows, pushed_for_recent_failures]) == [
            "service-only regression title",
        ]

        (staged["state_dir"] / "demand").mkdir(parents=True, exist_ok=True)
        cycle_ledger.append_event(staged["state_dir"], {
            "phase": "proposed", "cycle_id": "cid-service-late", "demand_id": "priority-service-late",
        })
        assert demand._fold_completed(staged["state_dir"]) == set()

        # A second recovery boundary must recognize partial/service_only as
        # this cycle's resolution, not append a contradictory abandoned row.
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        repeated_rows = _read_ledger_rows(staged["state_dir"])
        resolutions = [
            row for row in repeated_rows
            if row.get("phase") == "outcome" and row.get("cycle_id") == "cid-service-late"
            and row.get("outcome") != "push_pending"
        ]
        assert len(resolutions) == 1
        assert resolutions[0]["outcome"] == "partial"

    def test_legacy_late_push_recovers_paths_from_surviving_branch(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-legacy-path-recovery", [])
        _run(work, "checkout", staged["branch"])
        _commit_file(work, "feature.py", "value = 1\\n", "feat: legacy feature")
        _run(work, "checkout", "main")

        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 1
        rows = _read_ledger_rows(staged["state_dir"])
        resolved = [
            row for row in rows
            if row.get("phase") == "outcome" and row.get("cycle_id") == "cid-legacy-path-recovery"
            and row.get("outcome") != "push_pending"
        ][-1]
        assert resolved["files_changed"] == ["feature.py"]
        assert resolved["delivered"] is True
        assert resolved["delivery_state"] == "known"
        assert resolved["outcome"] == "pushed_late"
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert len([
            row for row in _read_ledger_rows(staged["state_dir"])
            if row.get("phase") == "outcome" and row.get("cycle_id") == "cid-legacy-path-recovery"
            and row.get("outcome") != "push_pending"
        ]) == 1

    def test_late_push_with_old_empty_file_list_is_unknown_and_not_folded(self, tmp_path):
        from nanobot.runtime import demand
        _, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-legacy-empty", [])
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 1
        rows = _read_ledger_rows(staged["state_dir"])
        pushed = [r for r in rows if r.get("phase") == "outcome" and r.get("cycle_id") == "cid-legacy-empty"][-1]
        assert pushed["files_changed"] == []
        assert pushed["outcome"] == "pushed_late"
        assert pushed["reason"] == "delivery_unknown"
        assert pushed["verdict"] == "inconclusive"
        assert pushed["verdict_reason"] == "delivery_unknown"
        assert pushed["delivered"] is False
        assert pushed["delivery_state"] == "unknown"
        (staged["state_dir"] / "demand").mkdir(parents=True, exist_ok=True)
        cycle_ledger.append_event(staged["state_dir"], {
            "phase": "proposed", "cycle_id": "cid-legacy-empty", "demand_id": "priority-legacy-empty",
        })
        assert demand._fold_completed(staged["state_dir"]) == set()
        completed_path = staged["state_dir"] / "demand" / "completed.json"
        if completed_path.exists():
            completed = json.loads(completed_path.read_text(encoding="utf-8"))
            assert "priority-legacy-empty" not in completed.get("entries", {})

    def test_unchanged_main_pushes_late(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-late")

        resolved = bridge._finish_pending_pushes(work, staged["state_dir"])

        assert resolved == 1
        rows = _read_ledger_rows(staged["state_dir"])
        outcome_rows = [r for r in rows if r.get("phase") == "outcome" and r.get("cycle_id") == "cid-late"]
        assert [r["outcome"] for r in outcome_rows] == ["push_pending", "pushed_late"]
        assert _origin_main_sha(origin) != staged["main_sha"]
        # branch cleaned up after a successful late push, same as a normal integration.
        branches = _run(work, "branch", "--list", staged["branch"]).stdout
        assert staged["branch"] not in branches

    def test_moved_main_records_superseded_and_keeps_branch(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-superseded")

        # Simulate another cycle integrating meanwhile: origin/main advances
        # past the recorded main_sha_before.
        _commit_file(work, "other.py", "x = 1\n", "feat: unrelated change")
        _run(work, "push", "origin", "main")

        resolved = bridge._finish_pending_pushes(work, staged["state_dir"])

        assert resolved == 1
        rows = _read_ledger_rows(staged["state_dir"])
        outcome_rows = [r for r in rows if r.get("phase") == "outcome" and r.get("cycle_id") == "cid-superseded"]
        assert [r["outcome"] for r in outcome_rows] == ["push_pending", "superseded"]
        # branch kept for forensics — never merged/rebased/force-pushed.
        branches = _run(work, "branch", "--list", staged["branch"]).stdout
        assert staged["branch"] in branches

    def test_missing_branch_records_abandoned(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-abandoned")
        _run(work, "branch", "-D", staged["branch"])

        resolved = bridge._finish_pending_pushes(work, staged["state_dir"])

        assert resolved == 1
        rows = _read_ledger_rows(staged["state_dir"])
        outcome_rows = [r for r in rows if r.get("phase") == "outcome" and r.get("cycle_id") == "cid-abandoned"]
        assert [r["outcome"] for r in outcome_rows] == ["push_pending", "abandoned"]

    def test_second_call_does_not_duplicate_resolution(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-idempotent")

        first = bridge._finish_pending_pushes(work, staged["state_dir"])
        second = bridge._finish_pending_pushes(work, staged["state_dir"])

        assert first == 1
        assert second == 0
        rows = _read_ledger_rows(staged["state_dir"])
        outcome_rows = [r for r in rows if r.get("phase") == "outcome" and r.get("cycle_id") == "cid-idempotent"]
        assert [r["outcome"] for r in outcome_rows] == ["push_pending", "pushed_late"]

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_exact_pending_integration_reconciles_without_repeating_merge_or_push(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-exact-reconcile")
        base, head = _stage_running_integration(
            tmp_path, staged, "cid-exact-reconcile", advance_after_post_execution=True,
        )
        # An unrelated H1 cannot be legitimized merely because H2 passed smoke.
        checkpoint_path = staged["state_dir"] / "subagent_bridge" / "phase_checkpoint.json"
        payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        unrelated_tree = _run(work, "show", "-s", "--format=%T", head).stdout.strip()
        unrelated = _run(work, "commit-tree", unrelated_tree, "-p", base, "-m", "unrelated").stdout.strip()
        payload["memos"]["post_execution_head_sha"] = unrelated
        checkpoint_path.write_text(json.dumps(payload), encoding="utf-8")
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        payload["memos"]["post_execution_head_sha"] = staged["post_execution_head"]
        checkpoint_path.write_text(json.dumps(payload), encoding="utf-8")
        owner = staged["owner"]
        remote_before = _origin_main_sha(origin)
        counts = {"merge": 0, "push": 0, "reset": 0, "checkout": 0}
        import subprocess
        real_subprocess_run = subprocess.run
        merge = real_subprocess_run(
            bridge._git_cmd(work) + ["checkout", "main"], capture_output=True, text=True,
        )
        assert merge.returncode == 0, merge.stderr
        merge = real_subprocess_run(
            bridge._git_cmd(work) + [
                "merge", "--no-ff", staged["branch"], "-m", "lost response merge",
                "-m", f"Selfevo-Cycle: cid-exact-reconcile",
            ], capture_output=True, text=True,
        )
        assert merge.returncode == 0, merge.stderr
        remote_commit = real_subprocess_run(
            bridge._git_cmd(work) + ["rev-parse", "HEAD"], capture_output=True, text=True,
        ).stdout.strip()
        push = real_subprocess_run(
            bridge._git_cmd(work) + ["push", "origin", "main"], capture_output=True, text=True,
        )
        assert push.returncode == 0, push.stderr
        # Model the lost response: origin accepted the push, while the helper
        # reset local main to its recorded base and returned there before writing
        # the phase receipt; the fixture's one pending row remains durable.
        real_subprocess_run(
            bridge._git_cmd(work) + ["reset", "--hard", base], capture_output=True, text=True,
        )
        assert _origin_main_sha(origin) == remote_commit != remote_before
        _enable_test_journal_lock(monkeypatch)

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            if "reset" in argv:
                counts["reset"] += 1
            if "checkout" in argv:
                counts["checkout"] += 1
            return real_subprocess_run(args, *a, **kw)

        monkeypatch.setattr("subprocess.run", count_effects)
        prepared = bridge._prepare_repository_for_cycle(work, staged["state_dir"])
        assert prepared["pending_checkpoint_recovery"] is True
        assert prepared["pending_pushed"] == 1
        assert prepared["restored"] == "pending checkpoint recovery handled or held before repository preparation"
        assert counts == {"merge": 0, "push": 0, "reset": 0, "checkout": 0}
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "closed"
        assert snapshot.phase_receipts == (
            ("cid-exact-reconcile", "post_execution", staged["post_execution_head"]),
            ("cid-exact-reconcile", "smoke_gate", head),
            ("cid-exact-reconcile", "integration", head),
        )
        checkpoint = phase_checkpoint.load_checkpoint(staged["state_dir"], owner_id=owner)
        assert checkpoint is not None and checkpoint.status == "complete"
        assert checkpoint.memos["integration_main_sha"] == remote_commit
        assert _run(work, "rev-parse", "refs/heads/main").stdout.strip() == base
        assert _run(work, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
        outcomes = [
            row["outcome"] for row in _read_ledger_rows(staged["state_dir"])
            if row.get("phase") == "outcome" and row.get("cycle_id") == "cid-exact-reconcile"
        ]
        assert outcomes == ["push_pending", "pushed_late"]
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "closed"
        assert snapshot.phase_receipts[0] == (
            "cid-exact-reconcile", "post_execution", staged["post_execution_head"],
        )
        assert _origin_main_sha(origin) == remote_commit

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_completed_checkpoint_reconciles_after_fresh_process_before_consume_and_close(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-complete-restart")
        base, head = _stage_running_integration(tmp_path, staged, "cid-complete-restart")
        owner = staged["owner"]
        _run(work, "checkout", "main")
        _run(work, "merge", "--no-ff", staged["branch"], "-m", "lost response merge", "-m", "Selfevo-Cycle: cid-complete-restart")
        remote_commit = _run(work, "rev-parse", "HEAD").stdout.strip()
        assert _run(work, "push", "origin", "main").returncode == 0
        _run(work, "reset", "--hard", base)
        phase_checkpoint.complete_remote_integration(
            staged["state_dir"], owner_id=owner, cycle_id="cid-complete-restart",
            branch=staged["branch"], base_sha=base, head_sha=head,
            main_sha=remote_commit, repo_root=work,
        )
        # Simulate the process ending after durable checkpoint completion but
        # before consuming the integration receipt or closing the owner.
        snapshot_before = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot_before is not None and snapshot_before.route_status == "active"
        assert snapshot_before.phase_receipts == (
            ("cid-complete-restart", "post_execution", staged["post_execution_head"]),
            ("cid-complete-restart", "smoke_gate", head),
        )
        assert _run(work, "rev-parse", "refs/heads/main").stdout.strip() == base

        import subprocess, sys
        effects_path = staged["state_dir"] / "recovery-effects.txt"
        script = (
            "import importlib.util, runpy, sys; from pathlib import Path; "
            "root = Path(sys.argv[4]); sys.path.insert(0, str(root)); "
            "spec = importlib.util.spec_from_file_location('tests.test_bridge_cycle_branch', root / 'tests' / 'test_bridge_cycle_branch.py'); "
            "module = importlib.util.module_from_spec(spec); sys.modules['tests.test_bridge_cycle_branch'] = module; spec.loader.exec_module(module); "
            "runpy.run_path(str(root / 'tests' / 'test_bridge_late_push_pickup.py'))['_completed_checkpoint_recovery_worker']("
            "Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), root)"
        )
        recovered = subprocess.run(
            [sys.executable, "-c", script, str(staged["state_dir"]), str(work), str(effects_path), str(Path(__file__).resolve().parents[1])],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
        )
        assert recovered.returncode == 0, recovered.stderr
        assert not effects_path.exists() or not effects_path.read_text(encoding="utf-8").strip()
        assert _run(work, "rev-parse", "refs/heads/main").stdout.strip() == base
        checkpoint = phase_checkpoint.load_checkpoint(staged["state_dir"], owner_id=owner)
        assert checkpoint is not None and checkpoint.status == "complete"
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "closed"
        assert snapshot.phase_receipts == (
            ("cid-complete-restart", "post_execution", staged["post_execution_head"]),
            ("cid-complete-restart", "smoke_gate", head),
            ("cid-complete-restart", "integration", head),
        )
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        snapshot_after = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot_after == snapshot
        assert _run(work, "rev-parse", "refs/heads/main").stdout.strip() == base
        assert _origin_main_sha(origin) == remote_commit

    def test_reconciliation_uses_explicit_fresh_remote_main_even_when_fetch_refspec_is_narrow(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-fetch-main-ref")
        _base, _head = _stage_running_integration(tmp_path, staged, "cid-fetch-main-ref")
        _commit_file(work, "other.py", "other = True\n", "advance remote main")
        _run(work, "push", "origin", "main")
        remote_new = _origin_main_sha(origin)
        _run(work, "update-ref", "refs/remotes/origin/main", staged["main_sha"])
        _run(work, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
        counts = {"reset": 0, "close": 0}
        import subprocess
        real_subprocess_run = subprocess.run
        real_close = intent_journal.close_route_parent

        def count_commands(args, *a, **kw):
            argv = list(args)
            if "reset" in argv:
                counts["reset"] += 1
            return real_subprocess_run(args, *a, **kw)

        def count_close(*a, **kw):
            counts["close"] += 1
            return real_close(*a, **kw)

        monkeypatch.setattr("subprocess.run", count_commands)
        monkeypatch.setattr(intent_journal, "close_route_parent", count_close)
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert counts == {"reset": 0, "close": 0}
        assert _origin_main_sha(origin) == remote_new
        assert _run(work, "rev-parse", "refs/remotes/origin/main").stdout.strip() == remote_new
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "active"
        assert [row["outcome"] for row in _read_ledger_rows(staged["state_dir"]) if row.get("phase") == "outcome"] == ["push_pending"]

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_mismatched_remote_stays_held_without_merge_or_push(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-mismatch-reconcile")
        _base, head = _stage_running_integration(tmp_path, staged, "cid-mismatch-reconcile")
        owner = staged["owner"]
        remote_before = staged["main_sha"]

        # Move the remote to a valid merge commit with different branch head,
        # retaining the checkpoint's expected base and cycle trailer. The SHA
        # and trailer alone do not establish the expected tested head.
        _commit_file(work, "other.py", "other = True\n", "unrelated main change")
        _run(work, "push", "origin", "main")
        _run(work, "checkout", staged["branch"])
        _commit_file(work, "other.py", "other = True\n", "unrelated candidate change")
        wrong_head = _run(work, "rev-parse", "HEAD").stdout.strip()
        _run(work, "checkout", "main")
        merge = _run(
            work, "merge", "--no-ff", staged["branch"], "-m", "wrong branch-head merge",
            "-m", "Selfevo-Cycle: cid-mismatch-reconcile",
        )
        assert merge.returncode == 0, merge.stderr
        wrong_remote = _run(work, "rev-parse", "HEAD").stdout.strip()
        _run(work, "push", "origin", "main")
        assert _run(origin, "rev-list", "--parents", "-n", "1", "main").stdout.strip().split() == [
            wrong_remote, remote_before, wrong_head,
        ]
        remote_before = _origin_main_sha(origin)
        counts = {"merge": 0, "push": 0}
        import subprocess
        real_subprocess_run = subprocess.run

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            return real_subprocess_run(args, *a, **kw)

        monkeypatch.setattr("subprocess.run", count_effects)
        monkeypatch.setattr(bridge, "_restore_to_main", lambda *_a, **_k: True)
        before_checkpoint = (staged["state_dir"] / "subagent_bridge" / "phase_checkpoint.json").read_bytes()
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert counts == {"merge": 0, "push": 0}
        assert _origin_main_sha(origin) == remote_before
        after_checkpoint = (staged["state_dir"] / "subagent_bridge" / "phase_checkpoint.json").read_bytes()
        assert after_checkpoint == before_checkpoint
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "active"
        assert snapshot.phase_receipts == (
            ("cid-mismatch-reconcile", "post_execution", head),
            ("cid-mismatch-reconcile", "smoke_gate", head),
        )
        outcomes = [
            row["outcome"] for row in _read_ledger_rows(staged["state_dir"])
            if row.get("phase") == "outcome" and row.get("cycle_id") == "cid-mismatch-reconcile"
        ]
        assert outcomes == ["push_pending"]
        checkpoint = phase_checkpoint.load_checkpoint(staged["state_dir"], owner_id=owner)
        assert checkpoint is not None and checkpoint.status == "running"

    def test_startup_holds_real_pending_checkpoint_before_repository_preparation(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-startup-boundary")
        _base, head = _stage_running_integration(tmp_path, staged, "cid-startup-boundary")
        owner = staged["owner"]

        # Leave a clean local main at the recorded base while origin/main has
        # moved to a different commit. The pending checkpoint is real, but the
        # remote evidence is not the exact integration identity.
        _run(work, "checkout", "main")
        _commit_file(work, "unrelated.py", "unrelated = True\n", "unrelated remote change")
        _run(work, "push", "origin", "main")
        remote_before = _origin_main_sha(origin)
        _run(work, "reset", "--hard", staged["main_sha"])
        main_before = _run(work, "rev-parse", "refs/heads/main").stdout.strip()
        checkpoint_path = staged["state_dir"] / "subagent_bridge" / "phase_checkpoint.json"
        checkpoint_before = checkpoint_path.read_bytes()
        owner_rows_before = intent_journal.read_owner_records(staged["state_dir"], owner)
        snapshot_before = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        counts = {"restore": 0, "catch_up": 0, "staged": 0, "merge": 0, "push": 0}
        real_restore = bridge._restore_to_main
        real_catch_up = bridge._catch_up_main
        real_staged = bridge._pickup_staged_promotions

        def count_restore(*args, **kwargs):
            counts["restore"] += 1
            return real_restore(*args, **kwargs)

        def count_catch_up(*args, **kwargs):
            counts["catch_up"] += 1
            return real_catch_up(*args, **kwargs)

        def count_staged(*args, **kwargs):
            counts["staged"] += 1
            return real_staged(*args, **kwargs)

        import subprocess
        real_run = subprocess.run

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            return real_run(args, *a, **kw)

        monkeypatch.setattr(bridge, "_restore_to_main", count_restore)
        monkeypatch.setattr(bridge, "_catch_up_main", count_catch_up)
        monkeypatch.setattr(bridge, "_pickup_staged_promotions", count_staged)
        monkeypatch.setattr("subprocess.run", count_effects)
        prepared = bridge._prepare_repository_for_cycle(work, staged["state_dir"])

        assert prepared["pending_checkpoint_recovery"] is True
        assert prepared["pending_pushed"] == 0
        assert counts == {"restore": 0, "catch_up": 0, "staged": 0, "merge": 0, "push": 0}
        assert _run(work, "rev-parse", "refs/heads/main").stdout.strip() == main_before
        assert _origin_main_sha(origin) == remote_before
        assert checkpoint_path.read_bytes() == checkpoint_before
        assert intent_journal.read_owner_records(staged["state_dir"], owner) == owner_rows_before
        assert intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle") == snapshot_before
        assert phase_checkpoint.load_checkpoint(staged["state_dir"], owner_id=owner).head_sha == head

    def test_post_push_crash_holds_without_duplicate_integration(self, tmp_path, monkeypatch):
        """ADR-058 #2180: incomplete merge identity must remain held.

        This historical fixture omits the cycle trailer, so even matching
        parents cannot settle the running checkpoint or authorize a retry.
        """
        origin, work = _init_repo(tmp_path)
        (work / "memory").mkdir()
        _commit_file(work, "memory/index.md", "# Index\n", "docs: add curator index")
        _run(work, "push", "origin", "main")
        staged = _stage_push_pending(tmp_path, work, "cid-post-push-crash")
        _enable_test_journal_lock(monkeypatch)
        _base, _head = _stage_running_integration(tmp_path, staged, "cid-post-push-crash")
        from tests.test_curator_staging_pickup import _write_manifest
        _write_manifest(staged["state_dir"], [{
            "path": "memory/facts/staged.md", "action": "create",
            "payload_file": "memory__facts__staged.md",
            "index_line": "- [Staged](memory/facts/staged.md)",
            "index_rel": "memory/index.md",
        }])
        origin_before = _origin_main_sha(origin)

        # Simulate the bridge's non-ff integration effect succeeding while
        # the terminal receipt write is lost. Keep push_pending as the only
        # durable outcome record.
        _run(work, "checkout", staged["branch"])
        branch_head = _run(work, "rev-parse", "HEAD").stdout.strip()
        _run(work, "checkout", "main")
        merge = _run(
            work, "merge", "--no-ff", staged["branch"],
            "-m", f"merge: integrate {staged['branch']} (late push, cycle cid-post-push-crash)",
        )
        assert merge.returncode == 0, merge.stderr
        push = _run(work, "push", "origin", "main")
        assert push.returncode == 0, push.stderr
        origin_after_effect = _origin_main_sha(origin)
        assert origin_after_effect != origin_before
        _run(work, "checkout", staged["branch"])
        merge_parents = _run(origin, "rev-list", "--parents", "-n", "1", "main").stdout.strip().split()
        assert merge_parents == [origin_after_effect, staged["main_sha"], branch_head]
        counts = {"merge": 0, "push": 0}
        import subprocess
        real_subprocess_run = subprocess.run

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            return real_subprocess_run(args, *a, **kw)

        monkeypatch.setattr("subprocess.run", count_effects)
        monkeypatch.setattr(bridge, "_restore_to_main", lambda *_a, **_k: True)
        prepared = bridge._prepare_repository_for_cycle(work, staged["state_dir"])

        assert prepared["restored"] == "pending checkpoint recovery handled or held before repository preparation"
        assert prepared["pending_pushed"] == 0
        assert prepared["pending_checkpoint_recovery"] is True
        assert prepared["staged_promoted"] == 0
        from nanobot.runtime.knowledge_curator import load_staged_manifest
        assert len(load_staged_manifest(staged["state_dir"])) == 1
        assert counts == {"merge": 0, "push": 0}
        assert _origin_main_sha(origin) == origin_after_effect
        rows = _read_ledger_rows(staged["state_dir"])
        outcomes = [r for r in rows if r.get("phase") == "outcome" and r.get("cycle_id") == "cid-post-push-crash"]
        assert [r["outcome"] for r in outcomes] == ["push_pending"]
        checkpoint = phase_checkpoint.load_checkpoint(
            staged["state_dir"], owner_id=staged["owner"],
        )
        assert checkpoint is not None and checkpoint.status == "running"
        branches = _run(work, "branch", "--list", staged["branch"]).stdout
        assert staged["branch"] in branches

    def test_no_pending_rows_is_a_cheap_noop(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        state_dir = tmp_path / "state"
        assert bridge._finish_pending_pushes(work, state_dir) == 0

    def test_strict_cycle_ledger_parser_rejects_unreadable_shapes(self):
        for raw in (b'{}', b'[]\n', b'{"x":1,"x":2}\n', b'{}\nnot-json\n'):
            try:
                bridge._parse_strict_cycle_ledger(raw)
            except (ValueError, UnicodeError):
                pass
            else:
                raise AssertionError(f"strict parser accepted invalid ledger bytes: {raw!r}")
        assert bridge._parse_strict_cycle_ledger(b'{}\n') == [{}]

    def test_missing_cycle_ledger_is_noop_without_initialized_ledger_dir(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        state_dir = tmp_path / "empty-state"
        assert bridge._finish_pending_pushes(work, state_dir) == 0

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_late_push_pickup_reads_at_most_limit_plus_one_before_holding(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-oversize-ledger")
        ledger_path = staged["state_dir"] / "ledger" / "cycles.jsonl"
        original_bytes = _read_ledger_rows(staged["state_dir"])
        ledger_path.write_bytes(b"x" * (bridge._MAX_ACTIVE_CYCLE_LEDGER_BYTES + 10))
        real_open = Path.open
        read_sizes = []

        class BoundedReader:
            def __init__(self, raw):
                self.raw = raw

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                self.raw.close()

            def read(self, size=-1):
                read_sizes.append(size)
                return self.raw.read(size)

        def track_open(path, *args, **kwargs):
            raw = real_open(path, *args, **kwargs)
            if path == ledger_path:
                return BoundedReader(raw)
            return raw

        monkeypatch.setattr(Path, "open", track_open)
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert read_sizes == [bridge._MAX_ACTIVE_CYCLE_LEDGER_BYTES + 1]
        assert _origin_main_sha(origin) == staged["main_sha"]
        assert ledger_path.stat().st_size > bridge._MAX_ACTIVE_CYCLE_LEDGER_BYTES
        assert original_bytes[-1]["outcome"] == "push_pending"

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_late_push_pickup_holds_when_initialized_ledger_file_is_missing(self, tmp_path):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-late-missing-ledger")
        ledger_path = staged["state_dir"] / "ledger" / "cycles.jsonl"
        ledger_path.unlink()
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert not ledger_path.exists()
        assert _origin_main_sha(origin) == staged["main_sha"]

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_pending_row_without_owner_provenance_holds_instead_of_legacy_replay(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-unknown-owner")
        ledger_path = staged["state_dir"] / "ledger" / "cycles.jsonl"
        rows = _read_ledger_rows(staged["state_dir"])
        rows[0].pop("checkpoint_mode")
        rows[0].pop("checkpoint_owner_id", None)
        ledger_path.write_text(
            "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows), encoding="utf-8",
        )
        counts = {"merge": 0, "push": 0}
        import subprocess
        real_subprocess_run = subprocess.run

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            return real_subprocess_run(args, *a, **kw)

        monkeypatch.setattr("subprocess.run", count_effects)
        assert intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle") is None
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert counts == {"merge": 0, "push": 0}
        assert _origin_main_sha(origin) == staged["main_sha"]
        assert [row["outcome"] for row in _read_ledger_rows(staged["state_dir"])] == ["push_pending"]

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_integration_reconciliation_holds_when_active_ledger_is_missing(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-missing-ledger")
        _base, _head = _stage_running_integration(tmp_path, staged, "cid-missing-ledger")
        ledger_path = staged["state_dir"] / "ledger" / "cycles.jsonl"
        ledger_path.unlink()
        monkeypatch.setattr(
            cycle_ledger, "read_events",
            lambda _state_dir: [{
                "phase": "outcome", "cycle_id": "cid-missing-ledger",
                "outcome": "push_pending", "branch": staged["branch"],
                "main_sha_before": staged["main_sha"], "files_changed": ["feature.py"],
                "checkpoint_mode": "checkpointed", "checkpoint_owner_id": staged["owner"],
            }],
        )
        counts = {"merge": 0, "push": 0}
        import subprocess
        real_subprocess_run = subprocess.run

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            return real_subprocess_run(args, *a, **kw)

        monkeypatch.setattr("subprocess.run", count_effects)
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert counts == {"merge": 0, "push": 0}
        assert not ledger_path.exists()
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "active"
        checkpoint = phase_checkpoint.load_checkpoint(
            staged["state_dir"], owner_id=staged["owner"],
        )
        assert checkpoint is not None and checkpoint.status == "running"

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_integration_reconciliation_holds_when_active_ledger_is_torn(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-torn-ledger")
        _base, _head = _stage_running_integration(tmp_path, staged, "cid-torn-ledger")
        ledger_path = staged["state_dir"] / "ledger" / "cycles.jsonl"
        ledger_path.write_bytes(ledger_path.read_bytes()[:-1])
        counts = {"merge": 0, "push": 0}
        import subprocess
        real_subprocess_run = subprocess.run

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            return real_subprocess_run(args, *a, **kw)

        monkeypatch.setattr("subprocess.run", count_effects)
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert counts == {"merge": 0, "push": 0}
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "active"
        checkpoint = phase_checkpoint.load_checkpoint(
            staged["state_dir"], owner_id=staged["owner"],
        )
        assert checkpoint is not None and checkpoint.status == "running"

    # @lat: [[architecture#Architecture and domain overview#State and deployment boundaries]]
    def test_integration_reconciliation_holds_when_pending_row_is_duplicated(self, tmp_path, monkeypatch):
        origin, work = _init_repo(tmp_path)
        _enable_test_journal_lock(monkeypatch)
        staged = _stage_push_pending(tmp_path, work, "cid-duplicate-pending")
        _base, _head = _stage_running_integration(tmp_path, staged, "cid-duplicate-pending")
        cycle_ledger.record_cycle_outcome(
            staged["state_dir"], "cid-duplicate-pending", "push_pending", "push_pending",
            ["feature.py"], staged["branch"], main_sha_before=staged["main_sha"],
        )
        counts = {"merge": 0, "push": 0}
        import subprocess
        real_subprocess_run = subprocess.run

        def count_effects(args, *a, **kw):
            argv = list(args)
            if "merge" in argv:
                counts["merge"] += 1
            if "push" in argv:
                counts["push"] += 1
            return real_subprocess_run(args, *a, **kw)

        monkeypatch.setattr("subprocess.run", count_effects)
        assert bridge._finish_pending_pushes(work, staged["state_dir"]) == 0
        assert counts == {"merge": 0, "push": 0}
        snapshot = intent_journal.read_route_parent_state(staged["state_dir"], "bridge.cycle")
        assert snapshot is not None and snapshot.route_status == "active"
        checkpoint = phase_checkpoint.load_checkpoint(
            staged["state_dir"], owner_id=staged["owner"],
        )
        assert checkpoint is not None and checkpoint.status == "running"

    def test_pending_open_increment_cleared_on_late_push_success(self, tmp_path):
        """N3 (round 2 external re-check, architect resolution
        2026-09-26): a late push is a genuine integration success --
        exactly like the immediate ``_integrate_cycle_to_main`` path,
        it must clear a pending open increment for the SAME cycle_id.
        Without this, a kept increment that finishes via late push
        still reads as pending forever, and the next ``keep`` fails
        with ``resume_branch_missing`` although the work already
        integrated.
        """
        from nanobot.runtime import open_increment

        origin, work = _init_repo(tmp_path)
        staged = _stage_push_pending(tmp_path, work, "cid-late-pending")

        open_increment.record_supply_interruption(
            staged["state_dir"], "cid-late-pending",
            retry_key="n3-late-push-test", plan_text="finish the kept increment",
            candidate_id=None, selfevo_repo=work, branch=staged["branch"],
        )
        assert open_increment.pending_open_increment(staged["state_dir"]) is not None

        resolved = bridge._finish_pending_pushes(work, staged["state_dir"])
        assert resolved == 1

        assert open_increment.pending_open_increment(staged["state_dir"]) is None, (
            "a successful late push must clear the pending open increment for this cycle"
        )
