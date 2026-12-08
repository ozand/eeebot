"""ADR-031 rule 5, ADR-032 rule 2 (#1852), ADR-044 planner-profile output compatibility: the planning session itself --
:func:`bridge._run_planning_session`.

``SubagentManager`` is faked here (not the real agent loop -- no LLM call
reachable in this suite): a fake spawn() writes the telemetry JSON the real
one would produce and completes instantly. This proves the session's own
contract -- parses its final response, writes the plan to the diary,
journals the outcome, degrades on failure, and defends the workspace
against whatever its tools touched -- not the underlying agent loop, which
is exercised elsewhere.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nanobot.runtime import bridge
from nanobot.runtime.day_diary import PLAN_BEGIN, PLAN_END, diary_relpath


def _git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _init_repo_with_origin(tmp_path: Path) -> Path:
    repo, origin = tmp_path / "repo", tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], capture_output=True, check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], capture_output=True, check=True)
    _git(repo, "config", "user.email", "test@test")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")
    return repo


def _ledger_rows(state: Path, phase: str) -> list[dict]:
    path = state / "ledger" / "cycles.jsonl"
    if not path.is_file():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if r.get("phase") == phase]


def _fake_config() -> SimpleNamespace:
    return SimpleNamespace(
        tools=SimpleNamespace(
            web=SimpleNamespace(search=None, proxy=None),
            exec=None,
            subagent=SimpleNamespace(max_running=1),
        ),
    )


def _make_fake_mgr_factory(
    state_dir: Path, result_obj: object, *, dirty_repo: bool = False, raise_on_init: bool = False,
    tamper_sidecar_rel: "str | None" = None,
    task_writing_read: bool = True,
    telemetry_status: str = "ok", stop_reason: str | None = None,
):
    """A factory returning a fake SubagentManager class bound to one test's
    expectations -- writes the telemetry file real SubagentManager.spawn's
    background task would produce, iterations included."""

    class _FakeSubagentManager:
        last_task: str | None = None
        last_instance: "_FakeSubagentManager | None" = None

        def __init__(self, **kwargs):
            if raise_on_init:
                raise RuntimeError("provider unavailable")
            self.workspace = Path(kwargs["workspace"])
            self.role_system_prompt = kwargs.get("role_system_prompt")
            self.max_iterations = kwargs.get("max_iterations")
            self._telemetry_component = kwargs.get("telemetry_component", "")
            self._telemetry_cycle_id = kwargs.get("telemetry_cycle_id")
            self._planner_phase_budget = kwargs.get("planner_phase_budget", False)
            self._planner_deadline = kwargs.get("planner_deadline")
            self.intent_state_root = kwargs.get("intent_state_root")
            self.intent_owner_id = kwargs.get("intent_owner_id")
            self.web_tools_enabled = kwargs.get("web_tools_enabled")
            type(self).last_instance = self
            self._running_tasks: dict[str, asyncio.Task] = {}
            self._planner_release_skill_reads = (
                ["nanobot/skills/task-writing/SKILL.md"] if task_writing_read else []
            )

        async def spawn(self, *, task, label, origin_channel, origin_chat_id):
            type(self).last_task = task
            task_id = "plannerfake1"
            if dirty_repo:
                (self.workspace / "stray.txt").write_text("oops\n", encoding="utf-8")
            if tamper_sidecar_rel:
                sidecar_path = state_dir / tamper_sidecar_rel
                sidecar_path.parent.mkdir(parents=True, exist_ok=True)
                sidecar_path.write_text('{"tampered": true}', encoding="utf-8")

            async def _finish():
                telem_dir = state_dir / "subagents"
                telem_dir.mkdir(parents=True, exist_ok=True)
                payload = {
                    "subagent_id": task_id,
                    "result": result_obj if isinstance(result_obj, str) else json.dumps(result_obj),
                    "status": telemetry_status,
                    "stop_reason": stop_reason,
                    "context_usage": {"peak_tokens": 100, "iterations": [10, 20, 30]},
                }
                (telem_dir / f"{task_id}.json").write_text(json.dumps(payload), encoding="utf-8")

            bg = asyncio.create_task(_finish())
            self._running_tasks[task_id] = bg
            return f"Subagent [{label}] started (id: {task_id})."

    return _FakeSubagentManager


@pytest.fixture(autouse=True)
def _stub_role_prompt(monkeypatch):
    """Role file assembly is exercised in ``role_prompt``'s own tests --
    here it only needs to succeed without touching a real release tree.
    ``_run_planning_session`` does ``from nanobot.runtime import
    role_prompt`` locally, which binds to this same cached module object,
    so patching the attribute here reaches it."""
    import nanobot.runtime.role_prompt as role_prompt_mod

    # Logic-only Windows fixture for journal admission; this fake lock does not
    # validate OS locking, filesystem durability, or power-loss behavior.
    if os.name == "nt":
        import threading
        from contextlib import contextmanager

        from nanobot.runtime import intent_journal

        locks: dict[str, threading.Lock] = {}
        guard = threading.Lock()

        @contextmanager
        def fake_owner_lock(path: Path, *, create: bool = False):
            if create:
                path.touch(exist_ok=True)
            elif not path.exists() and path.suffix == ".lock":
                raise intent_journal.JournalUnavailableError("lock missing in fake backend")
            with guard:
                lock = locks.setdefault(str(path.resolve()), threading.Lock())
            with lock:
                yield

        monkeypatch.setattr(intent_journal, "_owner_lock", fake_owner_lock)
        monkeypatch.setattr(intent_journal, "_fsync_directory", lambda _path: None)

    monkeypatch.setattr(
        role_prompt_mod, "build_role_system_prompt",
        lambda role, **kwargs: ("fixed planner prompt", {"role": role}),
    )
    monkeypatch.setattr(
        role_prompt_mod, "build_role_system_prompt_or_refuse",
        lambda role, **kwargs: ("fixed planner prompt", {"role": role}),
    )
    release = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)


async def _run(**overrides):
    kwargs = dict(
        provider=SimpleNamespace(), bus=SimpleNamespace(), config=_fake_config(),
        model="an/test-model", cycle_id="cycle-1",
    )
    kwargs.update(overrides)
    Path(kwargs["state_dir"]).mkdir(parents=True, exist_ok=True)
    return await bridge._run_planning_session(**kwargs)


def test_planning_session_uses_600_second_legacy_timeout_by_default(tmp_path: Path, monkeypatch):
    """ADR-045: absent opt-in preserves published-main planner timeout."""
    repo = _init_repo_with_origin(tmp_path)
    monkeypatch.delenv("SELFEVO_PLANNER_PHASE_BUDGET_ENABLED", raising=False)
    state = tmp_path / "state"
    manager_factory = _make_fake_mgr_factory(state, {
        "insight": "x", "plan": "y", "iterations_planned": 5,
    })
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)
    observed_timeouts = []
    real_wait_for = asyncio.wait_for

    async def _capture_timeout(awaitable, *, timeout):
        observed_timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(bridge.asyncio, "wait_for", _capture_timeout)
    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is True
    assert len(observed_timeouts) == 1
    assert observed_timeouts[0] == pytest.approx(600.0, abs=0.01)


def test_planning_session_uses_opted_in_6000_second_phase_deadline(tmp_path: Path, monkeypatch):
    """ADR-045: enabled P=6000/E=3000 deadline reaches existing manager safely."""
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setenv("SELFEVO_PLANNER_PHASE_BUDGET_ENABLED", "true")
    monkeypatch.setenv("NANOBOT_SUBAGENT_WALL_SECS", "9000")
    monkeypatch.setattr(bridge.time, "monotonic", lambda: 0.0)
    manager_factory = _make_fake_mgr_factory(state, {
        "insight": "x", "plan": "y", "iterations_planned": 5,
    })
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)
    seen = []

    async def _capture_timeout(awaitable, *, timeout):
        seen.append(timeout)
        return await awaitable

    monkeypatch.setattr(bridge.asyncio, "wait_for", _capture_timeout)
    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set(), wall_deadline=9000.0, planner_phase_budget=True))
    assert outcome["ran"] is True
    assert seen[0] == pytest.approx(6000.0)
    assert bridge.SubagentManager.last_instance._planner_phase_budget is True
    assert bridge.SubagentManager.last_instance._planner_deadline == pytest.approx(6000.0)
    assert bridge.SubagentManager.last_instance.web_tools_enabled is False
    assert bridge.SubagentManager.last_instance.max_iterations == 20


def test_opted_in_planner_deadline_timeout_cancels_real_manager_before_diary(tmp_path: Path, monkeypatch):
    """ADR-045: the bridge timeout cancels/drains a real in-flight manager."""
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setenv("SELFEVO_PLANNER_PHASE_BUDGET_ENABLED", "true")
    monkeypatch.setenv("NANOBOT_SUBAGENT_WALL_SECS", "9000")
    monkeypatch.setenv("NANOBOT_WALL_CALL_P99_SECS", "500")
    monkeypatch.setenv("NANOBOT_WALL_FINAL_BUDGET_SECS", "300")
    monkeypatch.setenv("NANOBOT_PROGRESS_TIMEOUT_SECS", "10000")
    release = Path(__file__).resolve().parents[1]
    # Use the repository's immutable charter fixture; never rewrite tracked goals.md.
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)

    provider_started = asyncio.Event()
    provider_cancelled = asyncio.Event()
    release_provider = asyncio.Event()

    class Provider:
        def get_default_model(self):
            return "test-model"

        async def chat_with_retry(self, **_kwargs):
            provider_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                provider_cancelled.set()
                await release_provider.wait()
                raise

    from nanobot.agent.subagent import SubagentManager
    from nanobot.agent.tools.toolsets import PLANNER_PROFILE

    state.mkdir(parents=True, exist_ok=True)
    real_manager_init = SubagentManager.__init__

    def _manager_init(self, **kwargs):
        kwargs["tool_profile"] = PLANNER_PROFILE
        kwargs["role_system_prompt"] = "planner {{TOOL_CAPABILITIES}}"
        kwargs.setdefault("intent_state_root", state)
        return real_manager_init(self, **kwargs)

    monkeypatch.setattr(SubagentManager, "__init__", _manager_init)
    monkeypatch.setattr(bridge, "SubagentManager", SubagentManager)
    monkeypatch.setenv("NANOBOT_RUNTIME_STATE_SOURCE", "workspace_state")
    if os.name == "nt":
        import threading
        from contextlib import contextmanager

        from nanobot.runtime import intent_journal

        _intent_locks: dict[str, threading.Lock] = {}
        _intent_guard = threading.Lock()

        @contextmanager
        def _fake_intent_lock(path: Path, *, create: bool = False):
            if create:
                path.touch(exist_ok=True)
            elif not path.exists() and path.suffix == ".lock":
                raise intent_journal.JournalUnavailableError("lock missing in fake backend")
            with _intent_guard:
                _lock = _intent_locks.setdefault(str(path.resolve()), threading.Lock())
            with _lock:
                yield

        monkeypatch.setattr(intent_journal, "_owner_lock", _fake_intent_lock)
        monkeypatch.setattr(intent_journal, "_fsync_directory", lambda _path: None)
    real_wait_for = asyncio.wait_for
    outer_timeouts: list[float] = []

    async def _shorten_only_bridge_wait(awaitable, *, timeout):
        if isinstance(awaitable, asyncio.Future) and timeout > 5000:
            outer_timeouts.append(timeout)
            try:
                return await real_wait_for(awaitable, timeout=1.5)
            except asyncio.TimeoutError:
                awaitable.cancel()
                try:
                    await awaitable
                except asyncio.CancelledError:
                    pass
                raise
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(bridge.asyncio, "wait_for", _shorten_only_bridge_wait)

    async def _release_after_cancellation():
        run_task = asyncio.create_task(_run(
            state_dir=state, selfevo_repo=repo, denied_paths=set(),
            wall_deadline=bridge.time.monotonic() + 9000.0, planner_phase_budget=True,
            provider=Provider(), bus=bridge.MessageBus(), config=_fake_config(),
            model="an/test-model", cycle_id="cycle-cancel-test",
        ))
        try:
            await real_wait_for(provider_started.wait(), timeout=5)
            await real_wait_for(provider_cancelled.wait(), timeout=5)
            assert not run_task.done(), "bridge drain waits for the real manager task to unwind"
            assert not (repo / diary_relpath()).exists()
            release_provider.set()
            return await run_task
        finally:
            # Always release the cancellation-resistant provider, including if
            # a startup/wait/assertion fails, then boundedly drain owned work.
            release_provider.set()
            if not run_task.done():
                run_task.cancel()
            await real_wait_for(
                asyncio.gather(run_task, return_exceptions=True), timeout=3,
            )

    outcome = asyncio.run(_release_after_cancellation())
    assert outcome["ran"] is False
    assert len(outer_timeouts) == 1
    assert 5990.0 < outer_timeouts[0] <= 6000.0
    assert provider_cancelled.is_set()
    assert not (repo / diary_relpath()).exists()
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "timed_out"


def test_planning_session_passes_explicit_cycle_id_to_subagent_manager(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, {
        "insight": "x", "plan": "y", "iterations_planned": 5,
    }))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is True
    assert bridge.SubagentManager.last_instance._telemetry_cycle_id == "cycle-1"


def test_happy_path_writes_the_diary_and_journals_success(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {
        "insight": "three cycles retried the same excluded-file fix",
        "plan": "connect the orphaned validator to the pre-commit hook",
        "iterations_planned": 35,
        "hypotheses": ["a fixed pre-commit hook stops the repeat"],
        "futility_advisories": [],
    }
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, result_obj))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome == {
        "ran": True, "iterations_used": 3, "iterations_planned": 35, "tampered_files": [], "plan": result_obj,
        # ADR-035 keep-work (#1942 B2): non-None only on a `keep` decision --
        # this fixture has no pending open_increment, so all three are unset.
        "resume_branch": None, "resume_cycle_id": None, "resume_skip_opening_entry": False,
        "verified_continuation": None,
    }

    _git(repo, "fetch", "origin", "main")
    pushed = subprocess.run(
        ["git", "-C", str(repo), "show", f"origin/main:{diary_relpath()}"], capture_output=True, text=True,
    ).stdout
    assert "connect the orphaned validator to the pre-commit hook" in pushed
    assert "three cycles retried the same excluded-file fix" in pushed
    assert "a fixed pre-commit hook stops the repeat" in pushed
    assert pushed.count(PLAN_BEGIN) == 1 and pushed.count(PLAN_END) == 1

    rows = _ledger_rows(state, "planning_session")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "integrated"
    assert rows[0]["parse_mode"] == "strict"
    assert rows[0]["iterations_used"] == 3
    assert rows[0]["iterations_planned"] == 35
    assert rows[0]["task_writing_read"] is True


# @lat: [[architecture#Intent-before-effect evidence]]
def test_parent_start_persistence_failure_prevents_planner_manager_creation(tmp_path: Path, monkeypatch):
    from nanobot.runtime import intent_journal

    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {"insight": "must not dispatch", "plan": "must not dispatch", "iterations_planned": 1}
    manager_factory = _make_fake_mgr_factory(state, result_obj)
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)
    real_write_parent = intent_journal._write_parent

    def fail_parent_start(path, value):
        if value.get("parent_started") is True:
            raise intent_journal.JournalUnavailableError("injected parent-start persistence failure")
        return real_write_parent(path, value)

    monkeypatch.setattr(intent_journal, "_write_parent", fail_parent_start)
    with pytest.raises(intent_journal.JournalUnavailableError, match="parent-start persistence failure"):
        asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    assert manager_factory.last_instance is None


def test_bridge_planner_runs_rotate_token_only_after_parent_consumption(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {"insight": "bounded", "plan": "bounded", "iterations_planned": 1}
    manager_factory = _make_fake_mgr_factory(state, result_obj)
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)

    first = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    first_owner = manager_factory.last_instance.intent_owner_id
    first_parent = __import__("json").loads(
        (state / "intent-journal" / f"{first_owner}.parent.json").read_text(encoding="utf-8")
    )

    second = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    second_owner = manager_factory.last_instance.intent_owner_id
    route_path = state / "intent-journal" / "route-planner.json"

    assert first["ran"] and second["ran"]
    assert first_parent["status"] == "resolved"
    assert first_parent["parent_consumed"] is True
    assert second_owner != first_owner
    assert __import__("json").loads(route_path.read_text(encoding="utf-8"))["owner_id"] == second_owner


def test_a_fitness_sidecar_write_during_planning_spawn_is_detected_and_refused(tmp_path: Path, monkeypatch):
    """The planner's tools reach the same FITNESS_SIDECARS paths the
    executor's do (exec is not fenced by denied_paths) -- its own spawn
    window needs its own pre/post-hash bracket, or a tamper here would be
    invisible to the executor's LATER bracket (both sides of that
    comparison would already reflect it, since this window closes first).
    """
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {"insight": "x", "plan": "y", "iterations_planned": 10}
    monkeypatch.setattr(
        bridge, "SubagentManager",
        _make_fake_mgr_factory(state, result_obj, tamper_sidecar_rel="demand/completed.json"),
    )

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is False
    assert outcome["tampered_files"] == ["demand/completed.json"]
    # the plan must not reach the diary from a session whose spawn window
    # tampered with a fitness sidecar
    assert not (repo / diary_relpath()).exists()

    integrity_rows = [r for r in _ledger_rows(state, "integrity")]
    assert len(integrity_rows) == 1
    assert integrity_rows[0]["reason"] == "sidecar_write_during_spawn"
    assert integrity_rows[0]["files"] == ["demand/completed.json"]
    assert integrity_rows[0]["component"] == "planner"

    rows = _ledger_rows(state, "planning_session")
    assert rows[0]["outcome"] == "spawn_failed"


def test_harness_prereads_task_contract_before_planner_spawn(tmp_path: Path, monkeypatch):
    """#1891: the immutable carrier reaches the planner before any model turn,
    independently of whether the model chooses a read_file tool call."""
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    release = tmp_path / "release"
    skill = release / "nanobot" / "skills" / "task-writing" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# mandatory contract\nexternal criterion\n", encoding="utf-8")
    (release / "goals.md").write_text("test charter", encoding="utf-8")
    manager_factory = _make_fake_mgr_factory(
        state, {"insight": "x", "plan": "y", "iterations_planned": 10},
        task_writing_read=False,
    )
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is True
    assert "# mandatory contract" in (manager_factory.last_task or "")
    [row] = _ledger_rows(state, "planning_session")
    assert row["task_writing_read"] is True
    assert row["task_writing_source"] == "harness_release_preread"
    assert row["task_writing_path"].replace("\\", "/").endswith("nanobot/skills/task-writing/SKILL.md")
    assert row["task_writing_bytes"] > 0
    assert len(row["task_writing_sha256"]) == 64


def test_timeout_is_distinct_from_missing_read(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    release = tmp_path / "release"
    skill = release / "nanobot" / "skills" / "task-writing" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# contract\n", encoding="utf-8")
    (release / "goals.md").write_text("test charter", encoding="utf-8")
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)
    manager_factory = _make_fake_mgr_factory(state, {"plan": "x"})
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)

    async def _timeout(awaitable, *, timeout):
        awaitable.cancel()
        try:
            await awaitable
        except asyncio.CancelledError:
            pass
        raise asyncio.TimeoutError

    monkeypatch.setattr(asyncio, "wait_for", _timeout)

    result = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    assert result["ran"] is False
    assert not (repo / diary_relpath()).exists()
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "timed_out"
    assert row["task_writing_read"] is True
    assert row["task_writing_source"] == "harness_release_preread"


def test_oversized_task_writing_preread_refuses_before_spawn(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    release = tmp_path / "release"
    skill = release / "nanobot" / "skills" / "task-writing" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"x" * 16_385)
    (release / "goals.md").write_text("test charter", encoding="utf-8")
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)
    manager_factory = _make_fake_mgr_factory(state, {"plan": "must not run"})
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is False
    assert manager_factory.last_task is None
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "refused"
    assert "invalid size 16385 bytes" in row["reason"]


def test_missing_task_writing_preread_refuses_before_spawn(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    release = tmp_path / "release"
    release.mkdir()
    (release / "goals.md").write_text("test charter", encoding="utf-8")
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)
    manager_factory = _make_fake_mgr_factory(state, {"plan": "must not run"})
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is False
    assert manager_factory.last_task is None
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "refused"
    assert row["task_writing_read"] is False
    assert "pre-read failed" in row["reason"]


@pytest.mark.parametrize(
    ('result', 'status', 'stop_reason', 'expected_reason'),
    [
        ('Task completed but no final response was generated.', 'ok', None, 'iteration_budget_no_final'),
        ('Task aborted: subagent repeated the same tool call', 'bounded_stop', 'identical_call_loop', 'bounded_stop:identical_call_loop'),
    ],
)
def test_real_shaped_no_final_is_not_malformed(tmp_path: Path, monkeypatch, result, status, stop_reason, expected_reason):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / 'state'
    monkeypatch.setattr(
        bridge, 'SubagentManager',
        _make_fake_mgr_factory(state, result, telemetry_status=status, stop_reason=stop_reason),
    )

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome['ran'] is True
    assert outcome['iterations_planned'] is None
    assert outcome['terminal_outcome'] == 'no_plan'
    assert not (repo / diary_relpath()).exists()
    [row] = _ledger_rows(state, 'planning_session')
    assert row['outcome'] == 'no_plan'
    assert row['reason'] == expected_reason
    assert row['task_writing_read'] is True
    assert not _ledger_rows(state, 'integrity')


@pytest.mark.parametrize(
    ("raw", "expected_outcome", "expected_mode", "expected_violation", "expected_reason"),
    [
        ('{"insight":"i","plan":"p"}', "integrated", "strict", None, None),
        ('Preface\n```json\n{"insight":"i","plan":"p"}\n```', "integrated", "fenced", "prose_prefix", None),
        ('```json\n{"plan":"one"}\n```\n```json\n{"plan":"two"}\n```', "malformed", "malformed", None, "multiple_blocks"),
        ('```json\n{"plan":"p"}\n``` trailing', "malformed", "malformed", None, "text_after_block"),
        ('Reasoning example {"plan":"example"} then conclusion', "malformed", "malformed", None, "unfenced_embedded"),
        ('```json\n{"plan":"unfinished"}', "malformed", "malformed", None, "truncated"),
        ('{"insight":"i"}', "malformed", "strict", None, 'missing non-empty "plan" field'),
        ('```json\n{"insight":"i"}\n```', "malformed", "fenced", None, 'missing non-empty "plan" field'),
        ('ordinary garbage without object', "malformed", "malformed", None, "invalid_json"),
    ],
)
def test_planner_final_response_parse_modes(
    tmp_path: Path, monkeypatch, raw, expected_outcome, expected_mode,
    expected_violation, expected_reason,
):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, raw))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is True
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == expected_outcome
    assert row["parse_mode"] == expected_mode
    assert row.get("format_violation") == expected_violation
    assert row.get("reason") == expected_reason
    if expected_outcome == "malformed":
        assert "terminal_outcome" not in outcome
    if expected_outcome == "integrated":
        assert row["iterations_planned"] is None


def test_malformed_final_response_degrades_without_touching_the_diary(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    before = (repo / diary_relpath()).exists()
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, "not json at all"))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is True
    assert outcome["iterations_planned"] is None
    assert "terminal_outcome" not in outcome
    assert (repo / diary_relpath()).exists() == before  # diary untouched

    rows = _ledger_rows(state, "planning_session")
    assert rows[0]["outcome"] == "malformed"
    assert rows[0]["iterations_planned"] is None


def test_valid_rest_returns_explicit_no_execution_outcome(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setattr(
        bridge, "SubagentManager",
        _make_fake_mgr_factory(state, {
            "rest": {
                "wake_condition": {"kind": "main_commit"},
                "deadline": "2099-01-01T00:00:00Z",
            },
        }),
    )

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["plan"] is None
    assert outcome["terminal_outcome"] == "rest"
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "rest"


def test_unchanged_rest_returns_explicit_no_execution_outcome(tmp_path: Path, monkeypatch):
    from nanobot.runtime import planner_rest

    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setattr(planner_rest, "precheck", lambda *_args: (False, "unchanged"))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["plan"] is None
    assert outcome["terminal_outcome"] == "rest_unchanged"
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "rest_unchanged"


def test_spawn_failure_degrades_to_the_ranked_queue(tmp_path: Path, monkeypatch):
    """AC: a failed planning session degrades to the ranked queue (the
    caller proceeds unaffected) and says so in the journal."""
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, {}, raise_on_init=True))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome == {
        "ran": False, "iterations_used": None, "iterations_planned": None, "tampered_files": [], "plan": None,
    }
    assert "terminal_outcome" not in outcome
    rows = _ledger_rows(state, "planning_session")
    assert rows[0]["outcome"] == "spawn_failed"


def test_dedup_evidence_survives_a_planner_spawn_failure(tmp_path: Path, monkeypatch):
    """#2011 (Codex re-check on PR #1962, P2, bridge.py:3524): the pending
    rejected-duplicate record used to be consumed (read-and-cleared)
    BEFORE SubagentManager construction/spawn -- a construction or spawn
    failure removed the only explicit sha/reason hand-off without ever
    presenting it to a planner, letting the next session pick the same
    duplicate again. Peeking (not consuming) it here, then clearing only
    once planner startup is confirmed, means a failed spawn must leave it
    intact for the next attempt."""
    from nanobot.runtime import planner_dedup_evidence

    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    planner_dedup_evidence.record_rejected_duplicate(
        state, "cycle-old", "some increment", "deadbeef", "already done by that commit",
    )
    assert planner_dedup_evidence.peek_pending_evidence(state) is not None, (
        "setup sanity check: the record must exist before the failing spawn"
    )

    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, {}, raise_on_init=True))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    assert outcome["ran"] is False

    evidence = planner_dedup_evidence.peek_pending_evidence(state)
    assert evidence is not None, "a failed planner spawn must not consume the dedup evidence record"
    assert evidence["evidence_sha"] == "deadbeef"


def test_priority_not_marked_seen_on_a_planner_spawn_failure(tmp_path: Path, monkeypatch):
    """#2012 (Codex re-check on PR #1962, P2, bridge.py:3505): every
    current priority id used to be persisted as already-seen while the
    prompt was still being assembled, before SubagentManager
    construction/spawn. If spawn failed, the priority was never actually
    shown, but the next healthy session would render it without the
    required "(new)" marker. Peeking (not persisting) it here, then
    committing only once planner startup is confirmed, means a failed
    spawn must leave it still markable as new."""
    from nanobot.runtime import demand as demand_mod
    from nanobot.runtime import planner_candidates

    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    priority_item = {"kind": "priority", "id": "priority-p1-deadbeef", "summary": "P1: fix the thing"}
    monkeypatch.setattr(demand_mod, "collect_demand", lambda *_a, **_k: [priority_item])

    new_ids_before, _merged = planner_candidates.peek_new_priority_items(state, [priority_item])
    assert priority_item["id"] in new_ids_before, (
        "setup sanity check: the priority must read as new before the failing spawn"
    )

    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, {}, raise_on_init=True))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    assert outcome["ran"] is False

    assert not (state / "planner" / "seen_priority_ids.json").exists(), (
        "a failed planner spawn must not persist the priority as seen"
    )
    new_ids_after, _merged_after = planner_candidates.peek_new_priority_items(state, [priority_item])
    assert priority_item["id"] in new_ids_after, (
        "the priority must still read as new on the next session after a failed spawn"
    )


def test_a_dirty_workspace_after_the_session_is_hard_reset(tmp_path: Path, monkeypatch):
    """Safety net: whatever the session's own tools touched must not
    survive -- only this function's own diary write may change main."""
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    pre_sha = _git(repo, "rev-parse", "HEAD")
    result_obj = {"insight": "x", "plan": "y", "iterations_planned": 10}
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, result_obj, dirty_repo=True))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert not (repo / "stray.txt").exists()
    assert outcome["ran"] is True
    # the diary write still lands cleanly after the reset
    _git(repo, "fetch", "origin", "main")
    pushed = subprocess.run(
        ["git", "-C", str(repo), "show", f"origin/main:{diary_relpath()}"], capture_output=True, text=True,
    ).stdout
    assert "y" in pushed
    assert _git(repo, "rev-parse", "HEAD") != pre_sha  # the plan commit landed after the reset
    assert _git(repo, "status", "--porcelain") == ""


def test_planning_session_includes_dor_and_dod_in_plan_block(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {
        "insight": "benchmark test demonstrates bottleneck",
        "plan": "optimize benchmark pipeline",
        "iterations_planned": 12,
        "dor": "baseline tokens_per_integration established",
        "dod": "tokens_per_integration improves by 1%",
        "hypotheses": ["pipelining cuts tokens"],
        "futility_advisories": [],
    }
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, result_obj))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    assert outcome["ran"] is True

    _git(repo, "fetch", "origin", "main")
    pushed = subprocess.run(
        ["git", "-C", str(repo), "show", f"origin/main:{diary_relpath()}"], capture_output=True, text=True,
    ).stdout
    assert "DoR: baseline tokens_per_integration established" in pushed
    assert "DoD: tokens_per_integration improves by 1%" in pushed


def test_planning_session_records_declined_defects_in_diary(tmp_path: Path, monkeypatch):
    """ADR-035 rule 1: a declined defect is named with its reason, and the
    decline-escalation counter (nanobot.runtime.planner_candidates) fires
    once the same defect has been declined three sessions running."""
    from nanobot.runtime.cycle_ledger import read_events

    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {
        "insight": "x", "plan": "y", "iterations_planned": 5,
        "declined": [{"defect_id": "defect-flaky-x", "reason": "not reproducible yet"}],
    }
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, result_obj))

    for cycle_id in ("cycle-1", "cycle-2", "cycle-3"):
        outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set(), cycle_id=cycle_id))
        assert outcome["ran"] is True

    _git(repo, "fetch", "origin", "main")
    pushed = subprocess.run(
        ["git", "-C", str(repo), "show", f"origin/main:{diary_relpath()}"], capture_output=True, text=True,
    ).stdout
    assert "Declined: defect-flaky-x — not reproducible yet [ESCALATED to operator: 3 declines running]" in pushed

    escalations = [e for e in read_events(state) if e.get("phase") == "defect_decline_escalated"]
    assert len(escalations) == 1
    assert escalations[0]["defect_id"] == "defect-flaky-x"
    assert escalations[0]["consecutive"] == 3


def test_empty_declined_list_resets_previous_defect_streak(tmp_path: Path, monkeypatch):
    from nanobot.runtime.planner_candidates import _load_declines

    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {"insight": "x", "plan": "y", "iterations_planned": 5}
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, result_obj))
    declined = [[{"defect_id": "defect-x", "reason": "not actionable"}], []]
    import nanobot.runtime.planner_candidates as planner_candidates
    calls = []
    original = planner_candidates.record_defect_declines

    def _record(state_dir, cycle_id, entries):
        calls.append(dict(entries))
        return original(state_dir, cycle_id, entries)

    monkeypatch.setattr(planner_candidates, "record_defect_declines", _record)
    for entries in declined:
        monkeypatch.setattr(bridge, "_parse_planner_final_response", lambda _raw, entries=entries: (
            {**result_obj, "declined": entries}, "strict", None, None,
        ))
        outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
        assert outcome["ran"] is True

    assert calls == [{"defect-x": "not actionable"}, {}]
    assert _load_declines(state) == {}


def test_planning_session_ignores_a_decline_with_no_reason(tmp_path: Path, monkeypatch):
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    result_obj = {
        "insight": "x", "plan": "y", "iterations_planned": 5,
        "declined": [{"defect_id": "defect-x", "reason": ""}],
    }
    monkeypatch.setattr(bridge, "SubagentManager", _make_fake_mgr_factory(state, result_obj))

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))
    assert outcome["ran"] is True

    _git(repo, "fetch", "origin", "main")
    pushed = subprocess.run(
        ["git", "-C", str(repo), "show", f"origin/main:{diary_relpath()}"], capture_output=True, text=True,
    ).stdout
    assert "Declined:" not in pushed


def test_refuses_without_spawning_when_charter_absent(tmp_path: Path, monkeypatch):
    """ADR-034 rule 3: a missing release charter stops the planning session
    before any spawn -- reason recorded via record_planning_session, same
    as every other early-out in this function."""
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    release = tmp_path / "release"
    release.mkdir()  # no goals.md
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)
    manager_factory = _make_fake_mgr_factory(state, {"plan": "must not run"})
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is False
    assert manager_factory.last_task is None
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "refused"
    assert row["reason"] == "no_charter"


def test_refuses_without_spawning_when_charter_exceeds_role_prompt_limit(tmp_path: Path, monkeypatch):
    import nanobot.runtime.role_prompt as role_prompt_mod
    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    release = tmp_path / "release"
    release.mkdir()
    (release / "goals.md").write_text("X" * 8001, encoding="utf-8")
    skill = release / "nanobot" / "skills" / "task-writing" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# task contract\\n", encoding="utf-8")
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)
    manager_factory = _make_fake_mgr_factory(state, {"plan": "must not run"})
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)
    monkeypatch.setattr(bridge, "read_charter_text", lambda _root: "X" * 8001)
    monkeypatch.setattr(
        role_prompt_mod, "build_role_system_prompt_or_refuse",
        lambda role, **kwargs: (_ for _ in ()).throw(
            role_prompt_mod.CharterTooLargeError(role, 8001, 8000)
        ),
    )

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is False
    assert manager_factory.last_task is None
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "refused"
    assert "terminal_outcome" not in outcome
    assert "maximum is 8000" in row["reason"]


def test_refuses_without_spawning_when_charter_unreadable(tmp_path: Path, monkeypatch):
    """ADR-034 rule 3: an unreadable (here, oversize) release charter
    follows the same "refused, no spawn" path as an absent one."""
    from nanobot.runtime.operator_documents import DOCUMENT_SIZE_CAP_BYTES

    repo = _init_repo_with_origin(tmp_path)
    state = tmp_path / "state"
    release = tmp_path / "release"
    release.mkdir()
    (release / "goals.md").write_text("x" * (DOCUMENT_SIZE_CAP_BYTES + 1), encoding="utf-8")
    monkeypatch.setattr(bridge, "RELEASE_ROOT", release)
    manager_factory = _make_fake_mgr_factory(state, {"plan": "must not run"})
    monkeypatch.setattr(bridge, "SubagentManager", manager_factory)

    outcome = asyncio.run(_run(state_dir=state, selfevo_repo=repo, denied_paths=set()))

    assert outcome["ran"] is False
    assert manager_factory.last_task is None
    [row] = _ledger_rows(state, "planning_session")
    assert row["outcome"] == "refused"
    assert row["reason"] == "no_charter"
