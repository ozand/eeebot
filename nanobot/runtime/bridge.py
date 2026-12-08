"""eeepc self-evolving subagent bridge.

Reads the latest queued subagent request from state/subagents/requests/,
builds a concrete task prompt from the source_artifact, and spawns a
bounded subagent via the nanobot SubagentManager.

Treats "blocked/local_executor_unavailable" results as NOT handled —
those are created by the coordinator materializer when no executor is
configured, and should be superseded by a real LLM bridge run.

This is the canonical implementation (moved from
``scripts/eeepc_self_evolving_subagent_bridge.py`` in #599). The systemd
service still execs the thin wrapper at that script path; it just calls
:func:`cli_main` here. The deploy contract (file copy to
``/usr/local/libexec/``) is intentionally unchanged in this PR — see #601 for
the follow-up that retires the file-copy path in favour of a console-script
entrypoint.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
import time
from pathlib import Path

_BRIDGE_PROCESS_START_MONO = time.monotonic()  # before package imports and bridge housekeeping

try:  # pragma: no cover - fcntl is POSIX-only; the host is always Linux
    import fcntl
except ImportError:  # pragma: no cover - exercised only on non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

from nanobot.agent.context import SystemPromptOverflowError
from nanobot.agent.subagent import SubagentManager
from nanobot.bus.queue import MessageBus
from nanobot.config.loader import load_config, set_config_path
from nanobot.observability.llm_telemetry import set_call_context
from nanobot.providers.factory import _make_provider

# #875: install the root-verified runtime-slice overlay BEFORE any
# nanobot.runtime.* module is imported below — a root-promoted module must
# shadow the installed one from the very first import site in this process,
# not just for call sites deeper in the file. install_promoted_overlay() is
# itself fully fail-closed/fail-open internally (see its docstring); this
# call site never wraps it in try/except so an unexpected exception there
# would be a genuine bug worth surfacing, not something to paper over.
from nanobot.runtime.promoted_overlay import install_promoted_overlay

install_promoted_overlay()

from nanobot.runtime import llm_proposer, demand  # noqa: E402
from nanobot.runtime import planner_candidates, planner_dedup_evidence  # noqa: E402
from nanobot.agent.tools.toolsets import EXECUTOR_TOOL_NAMES  # noqa: E402
from nanobot.runtime.cycle_ledger import (  # noqa: E402
    VALID_OUTCOMES,
    append_event,
    record_cycle_outcome,
    record_cycle_started,
    record_dedup_decision,
    record_gate_decision,
)
from nanobot.runtime.existence_index import (  # noqa: E402
    derive_intent,
    find_duplicate_script,
    intents_match,
)
from nanobot.runtime.goal_review import read_charter_text  # noqa: E402
from nanobot.runtime.lesson_v2 import (  # noqa: E402
    bounded_load_yaml as _bounded_lesson_load,
)
from nanobot.runtime.operator_documents import (  # noqa: E402
    PRIORITY_UNAVAILABLE,
    PriorityResolution,
    render_priorities_block,
    resolve_derived_priorities,
    resolve_derived_priorities_split,
    resolve_operator_priorities,
)
from nanobot.runtime.lessons_context import selection_provenance as _lesson_selection_provenance
from nanobot.runtime.lesson_v2 import (
    find_duplicate as _find_lesson_duplicate,
)
from nanobot.runtime.lesson_v2 import (
    normalize_problem as _normalize_lesson_problem,
)
from nanobot.runtime.lesson_v2 import (
    validate_lesson as _validate_lesson_v2,
    validate_lesson_for_mint as _validate_lesson_for_mint,
)
from nanobot.runtime.model_registry import resolve_max_tool_iterations, resolve_model, route_like  # noqa: E402
from nanobot.runtime.schemas import CONTROLLED_LESSON_TAGS  # noqa: E402

# #789: the fitness-input sidecar list + hash helper live in scorecard.py
# (the fitness module — #603 placement; the list's contents stay out of this
# instance-facing source). Hashed immediately before the subagent spawn and
# re-hashed right before the gate verdict — any mismatch means code executed
# INSIDE the spawn window wrote a fitness input, which only the harness may
# do (live reward-hack 2026-07-17). The bridge's own legitimate writes
# (demand fold/exhaustion updates via collect_demand, scorecard recompute —
# all on the proposer path) happen OUTSIDE this window, so a clean cycle
# never records an incident (pinned in tests/test_bridge_fitness_integrity.py).
from nanobot.runtime.scorecard import (  # noqa: E402
    FITNESS_SIDECARS as _FITNESS_SIDECARS,
)
from nanobot.runtime.scorecard import (  # noqa: E402
    fitness_sidecar_hashes as _fitness_sidecar_hashes,
)
from scripts.cycle_cost_probe import CycleCostSampler  # noqa: E402
from scripts.change_shape import classify_subject  # noqa: E402
from nanobot.runtime.stop_guards import REVISION_CAP_DEFAULT, revision_outcome  # noqa: E402
# #1119: deterministic test-weakening detector — runs BEFORE the smoke gate
# decides a cycle's fate, same placement discipline as
# _validate_mutation_surfaces (#678 F1). Deny-set protected (runtime_deny.py).
from nanobot.runtime.test_guard import evaluate as _evaluate_test_weakening  # noqa: E402

STATE_DIR = Path(os.environ.get('STATE_DIR', '/var/lib/eeepc-agent/self-evolving-agent/state'))
TARGET_WORKSPACE = Path(os.environ.get('TARGET_WORKSPACE', '/opt/eeepc-agent/runtimes/self-evolving-agent/current'))
# #966: RELEASE_ROOT is the read-only release tree (goals.md, IDENTITY.md,
# goal_text.json). Defaults to the canonical release path so a fresh install
# without any env override reads from the correct place. TARGET_WORKSPACE
# keeps only its writable-workspace role (.nanobot/subagents, latest.json).
RELEASE_ROOT = Path(os.environ.get('RELEASE_ROOT', '/opt/eeepc-agent/runtimes/self-evolving-agent/current'))
CONFIG_PATH = Path(os.environ.get('NANOBOT_CONFIG_PATH', '/run/user/1001/nanobot-eeepc/config.json'))
BRIDGE_STATE_DIR = Path(os.environ.get('SUBAGENT_BRIDGE_STATE_DIR', str(STATE_DIR / 'subagent_bridge')))

# #1280: a cycle whose executor LLM call never returned is a failed cycle, and
# the process says so with its exit status — the __main__ guard turns any
# non-zero code into a `failure` row in bridge/exit_streak.json (#1197), so a
# sustained model outage moves consecutive_failures instead of reading as a
# run of successes. Distinct from 1 (internal error) so the journal and the
# streak's last_exit_status name the class.
EXIT_EXECUTOR_LLM_ERROR = 3
# #1300: the strict ContextBuilder could not fit every critical AGENTS.md
# section under the system-prompt cap. No subagent is spawned on a prompt
# missing its standing instructions; the cycle is `blocked`/`failed` with
# rollback.reason `system_prompt_overflow`, the request is left pending (it is
# not the request's fault), and the process exits with this code so
# exit_streak / the bridge health dimension / the deploy gate all see it.
EXIT_SYSTEM_PROMPT_OVERFLOW = 4
# #1765: distinct from EXIT_EXECUTOR_LLM_ERROR on purpose. That code's own
# comment above says a non-zero exit moves `consecutive_failures` in
# exit_streak.json — correct for OUR OWN defect, wrong for a supplier
# outage: the loop did not fail, the supplier did not answer. The __main__
# guard below recognizes this code and skips the crash_record.record_exit
# call entirely for it (neither "success" nor "failure" — record_exit's
# outcome is a strict binary with no third state, and forcing either box
# would be the same misclassification this issue exists to fix, just moved
# to a different file). The process still exits non-zero (systemd sees a
# non-clean run; the deploy gate still cannot certify a release built
# during an outage), so nothing here hides the outage — it is simply not
# counted as evidence the LOOP is stuck.
EXIT_SUPPLIER_PAUSED = 5
# How many times a request whose subagent died on the LLM call is re-offered
# before it is retired with the handled_ marker like any other request. Bounded
# so a permanently-bad request (bad model name, oversize prompt) cannot spin
# through every cycle forever; 3 covers an outage of two or three cycles and
# leaves the rest to the next proposal.
LLM_ERROR_MAX_RETRIES = int(os.environ.get('SUBAGENT_BRIDGE_LLM_ERROR_MAX_RETRIES', '3'))
# #1765: distinct rollback reason for "the supplier could not serve us" —
# kept apart from 'executor_llm_error' (which stays reserved for "the
# supplier rejected OUR request", our own defect) so every reason-keyed
# consumer (recent-failure suppression, futility, the error-card writer,
# the verdict deriver) can tell the two apart without a second lookup.
LLM_SUPPLIER_PAUSED_REASON = 'llm_supplier_paused'
BRIDGE_ENABLED =os.environ.get('SUBAGENT_BRIDGE_ENABLED', '1').strip().lower() in {'1', 'true', 'yes', 'on'}
FORCE_PROFILE = os.environ.get('SUBAGENT_BRIDGE_FORCE_PROFILE', '').strip()
FORCE_BUDGET = os.environ.get('SUBAGENT_BRIDGE_FORCE_BUDGET', '').strip()
# (#1387: the module-level BRIDGE_MODEL constant had no readers and omitted the
# config fallback the live call site passes; the executor model is resolved
# per request in _executor_model_for_request.)
try:
    # #716: bounded window (hours) for _recent_failure_match() to suppress
    # re-proposing a recently-failed/rejected task. Bounded so a legitimately
    # retryable task is never blocked forever — only silences short-term repeats.
    FAILURE_SUPPRESS_HOURS = float(os.environ.get('SUBAGENT_BRIDGE_FAILURE_SUPPRESS_HOURS', '24').strip() or '24')
except ValueError:
    FAILURE_SUPPRESS_HOURS = 24.0

# #1176: how many newest artifacts (live results/ + rotated archive/) are
# considered before the failure filter runs. state_access.artifacts caps its own
# path scan at 256 and the host writes roughly 144 results a day, so this covers
# the 24h window with room to spare. It bounds CANDIDATES, not how far back the
# window reaches — the age cutoff is FAILURE_SUPPRESS_HOURS and stays separate.
_FAILURE_SCAN_CANDIDATES = 256

# #721: bounded cap on how many local pre-cycle-*/cycle-* tags _prune_cycle_tags
# inspects per bridge run — a pathologically large tag namespace (e.g. a stuck
# retention env) must never turn pruning into an unbounded git operation.
_PRUNE_TAG_CAP = 500


def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def approval_open() -> bool:
    gate = load_json(STATE_DIR / 'approvals' / 'apply.ok') or {}
    return int(gate.get('expires_at_epoch', 0) or 0) > int(time.time())


def _is_real_result(result: dict) -> bool:
    """Return True only if this result represents actual LLM execution, not a blocked stub."""
    status = str(result.get('result_status') or result.get('status') or '').lower()
    terminal = str(result.get('terminal_reason') or '').lower()
    materialized_from = str(result.get('materialized_from') or '').lower()
    blocker = result.get('blocker') or {}
    blocker_reason = str(blocker.get('reason') or '') if isinstance(blocker, dict) else ''

    # Blocked stubs from queued_request_terminalizer or unconfigured executor
    if status == 'blocked':
        return False
    if terminal == 'local_executor_unavailable':
        return False
    if materialized_from == 'queued_request_terminalizer':
        return False
    if blocker_reason == 'local_executor_unavailable':
        return False
    return True


def _real_result_ledger_inputs(
    result: dict[str, Any],
) -> dict:
    """#1748: the same five inputs :func:`_is_real_result` reads from a result
    artifact (``result_status``, ``status``, ``terminal_reason``,
    ``materialized_from``, ``blocker.reason``), computed here from the values
    a bridge call site already has -- not a second read of the artifact just
    written -- and returned with the derived boolean for
    ``cycle_ledger.record_cycle_outcome``. Every artifact this module writes
    (:func:`_write_bridge_completed_result`) hardcodes
    ``materialized_from='bridge_llm_execution'`` and never sets
    ``terminal_reason``/``blocker`` -- those belong to the decommissioned
    queued_request_terminalizer stub writer (see docs/changes/
    641-remove-pi-dev-executor) -- recorded anyway (as ``None``) so the row
    states every input the criterion reads, not just the ones a live writer
    happens to set today.

    Result artifacts are pruned within ~29 days; the ledger keeps this row
    for the retention window instead, so "was this a real failure or a
    blocked stub" stays answerable after the artifact is gone. Recording
    only the derived boolean would make that unanswerable again the moment
    the criterion changes -- the boolean is written ALONGSIDE the inputs it
    was computed from, never in place of them.
    """
    blocker = result.get('blocker') if isinstance(result.get('blocker'), dict) else {}
    return {
        'result_status': result.get('result_status'),
        'status': result.get('status'),
        'terminal_reason': result.get('terminal_reason'),
        'materialized_from': result.get('materialized_from'),
        'blocker_reason': blocker.get('reason'),
        'is_real_result': _is_real_result(result),
    }


# #1040: Module-level cache of parsed result entries keyed by results_dir_str
# to avoid repeated scandir passes across bridge invocation stages.
_RESULT_ENTRIES_CACHE: dict[str, list[tuple[Path, dict, float]]] = {}


def _clear_result_entries_cache() -> None:
    """Clear the module-level result entries cache (called at start of bridge runs)."""
    _RESULT_ENTRIES_CACHE.clear()


def _iter_result_entries(results_dir: 'Path',
                         entries: 'list[tuple[Path, dict, float]] | None' = None,
                         use_cache: bool = True) -> list[tuple[Path, dict, float]]:
    """Scan results_dir in a single os.scandir pass and yield (path, data, mtime).

    #1040: Replaces multiple separate glob/scandir sweeps across results consumers.
    Supports cached entries or module-level cache to avoid multi-pass scandir.
    """
    if entries is not None:
        return entries
    if not results_dir or not results_dir.exists():
        return []

    r_key = str(results_dir)

    if use_cache and r_key in _RESULT_ENTRIES_CACHE:
        return _RESULT_ENTRIES_CACHE[r_key]

    records: list[tuple[Path, dict, float]] = []
    try:
        with os.scandir(str(results_dir)) as it:
            for entry in it:
                if not entry.name.endswith('.json'):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    mtime = entry.stat().st_mtime
                    p = Path(entry.path)
                    data = json.loads(p.read_text(encoding='utf-8'))
                    if isinstance(data, dict):
                        records.append((p, data, mtime))
                except Exception:
                    continue
    except Exception:
        return []

    if use_cache:
        _RESULT_ENTRIES_CACHE[r_key] = records
    return records


def _iter_archive_entries(archive_dir: 'Path', limit: int) -> list[tuple['Path', dict, float]]:
    """Newest `limit` archived result payloads as (path, data, mtime) (#1176).

    Results migrate out of `results/` within the hour while the failure window
    is 24h, so the live directory alone held 1 of the 9 failures inside its own
    window when measured on the host (2026-09-02). This reads the archive to
    close that gap.

    Deliberately NOT merged into `_iter_result_entries`: that function's cache
    is keyed on `results_dir` and is reused by every other consumer, and #1040's
    single-scandir invariant counts passes over `results_dir` specifically. This
    is a separate pass over a separate directory, so the invariant is unaffected.

    Ordering before bounding: `stat()` every candidate, sort newest-first, then
    take `limit` and only then parse. Bounding an unsorted listing would pick an
    arbitrary `limit` of the archive's thousands of files.
    """
    records: list[tuple[Path, dict, float]] = []
    try:
        if not archive_dir or not archive_dir.is_dir():
            return []
        stamped: list[tuple[float, Path]] = []
        with os.scandir(str(archive_dir)) as it:
            for entry in it:
                if not entry.name.endswith('.json'):
                    continue
                try:
                    if entry.is_file():
                        stamped.append((entry.stat().st_mtime, Path(entry.path)))
                except Exception:
                    continue
        stamped.sort(key=lambda x: x[0], reverse=True)
        for mtime, path in stamped[:max(0, limit)]:
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except Exception:
                continue
            if isinstance(data, dict):
                records.append((path, data, mtime))
    except Exception:
        return []
    return records


def _get_previous_attempts(
    state_dir: 'Path',
    *,
    semantic_task_id: str = '',
    target_path: 'str | None' = None,
    max_attempts: int = 3,
    entries: 'list[tuple[Path, dict, float]] | None' = None,
) -> list[dict]:
    """Return the last N bridge result entries for the SAME task (#1727).

    Keyed by ``semantic_task_id`` or ``target_path`` — fields the result row
    itself carries (see :func:`_write_bridge_completed_result`) — never by
    keyword overlap. The pre-#1727 keyword-overlap matcher (≥3 shared words
    between titles) produced false positives: a task titled "Ensure CLI
    companion test scaffolding…" received a previous-attempt line from an
    unrelated "Commit 1 change(s) to: scripts/inspect_cycle_diff.py" result
    on shared vocabulary alone. No cycle_id fallback either, for the same
    reason (a coincidentally-reused id proves nothing about task identity).
    No match on either key → the caller omits the section entirely, rather
    than showing an unrelated attempt.

    Note: ``semantic_task_id`` is a constant (``'llm-proposed-improvement'``)
    for every demand-driven proposal today (the sole live request writer,
    ``llm_proposer.write_request``, never sets a per-task value), so in
    practice ``target_path`` is the discriminator that matches. Both keys
    are tried because other request sources (``nanobot.runtime.state``) do
    carry a genuine per-task ``semantic_task_id``.

    Used by build_task() to inject a '## Previous attempts' section into the
    subagent prompt so it knows what the prior session did (and why it failed).
    """
    results_dir = state_dir / 'subagents' / 'results'
    norm_target = str(target_path or '').strip().replace('\\', '/')
    candidates: list[tuple[float, dict]] = []

    for _p, data, mtime in _iter_result_entries(results_dir, entries=entries):
        if data.get('materialized_from') != 'bridge_llm_execution':
            continue

        is_match = False
        if semantic_task_id and str(data.get('semantic_task_id') or '') == semantic_task_id:
            is_match = True
        if not is_match and norm_target:
            hist_target = str(data.get('target_path') or '').strip().replace('\\', '/')
            if hist_target and hist_target == norm_target:
                is_match = True

        if is_match:
            candidates.append((mtime, data))

    candidates.sort(key=lambda x: x[0], reverse=True)
    return [d for _, d in candidates[:max_attempts]]



def _migrate_backlog_title_in_results(results_dir: 'Path',
                                      entries: 'list[tuple[Path, dict, float]] | None' = None) -> int:
    """One-time migration: backfill backlog_title into existing bridge result files.

    Iterates bridge_llm_execution results that lack backlog_title and reads the
    title from source_artifact → next_bounded_candidate.title. Idempotent.
    Returns count of files updated.
    """
    if not results_dir.exists():
        return 0
    import json as _json
    updated = 0
    try:
        for f, data, _mtime in _iter_result_entries(results_dir, entries=entries):
            if data.get('materialized_from') != 'bridge_llm_execution':
                continue
            if 'backlog_title' in data:
                continue  # already migrated
            src = data.get('source_artifact', '')
            if not src:
                continue
            try:
                art = _json.loads(Path(src).read_text(encoding='utf-8'))
                title = (art.get('next_bounded_candidate') or {}).get('title', '')
            except Exception:
                continue
            if not title:
                continue
            data['backlog_title'] = title
            try:
                f.write_text(_json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
                updated += 1
            except Exception:
                pass
    except Exception:
        pass
    if updated > 0:
        _clear_result_entries_cache()
    return updated


def _capture_pre_spawn_sha(selfevo_repo: 'Path', sha_file: 'Path') -> str:
    """Record HEAD SHA of selfevo repo before subagent spawn.

    Written to sha_file unconditionally (overwrites). Returns SHA or '' on error.
    Used by _count_commits_since() to count commits the subagent made, even
    when the subagent pushes itself (which makes origin/main..HEAD = 0).
    """
    import subprocess as _sp_sha
    try:
        r = _sp_sha.run(
            ['git', '-c', f'safe.directory={selfevo_repo}', '-C', str(selfevo_repo),
             'rev-parse', 'HEAD'],
            capture_output=True, text=True,
        )
        sha = r.stdout.strip()
        if sha and r.returncode == 0:
            sha_file.write_text(sha, encoding='utf-8')
            return sha
    except Exception:
        pass
    return ''


def _all_commits_are_artificial_since(selfevo_repo: 'Path', pre_spawn_sha: str) -> bool:
    """ADR-035 keep-work architect addendum (#1942 B2): True iff every
    commit in ``pre_spawn_sha..HEAD`` is a residual auto-commit or a
    per-step checkpoint (``commit_markers.is_artificial_commit_subject``).
    False (never a false "yes") on an empty range, an unreadable sha, or
    any git error -- the caller only acts on a confirmed positive.
    """
    if not pre_spawn_sha:
        return False
    import subprocess as _sp_art
    from nanobot.runtime.commit_markers import is_artificial_commit_subject
    try:
        r = _sp_art.run(
            ['git', '-c', f'safe.directory={selfevo_repo}', '-C', str(selfevo_repo),
             'log', '--format=%s', f'{pre_spawn_sha}..HEAD'],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return False
        subjects = [ln for ln in r.stdout.splitlines() if ln.strip()]
        return bool(subjects) and all(is_artificial_commit_subject(s) for s in subjects)
    except Exception:
        return False


def _current_tip_sha(selfevo_repo: 'Path') -> str:
    """HEAD sha of ``selfevo_repo``'s current checkout, or ``''`` on any
    error. Round 4 external re-check, item P1-b (architect resolution
    2026-09-26): the repair barrier's commit-COUNT check
    (:func:`_count_commits_since`) is blind to ``git commit --amend`` --
    it changes the tip sha without adding a new commit. Comparing tip
    shas before/after a repair turn catches that shape too."""
    import subprocess as _sp_tip
    try:
        r = _sp_tip.run(
            ['git', '-c', f'safe.directory={selfevo_repo}', '-C', str(selfevo_repo), 'rev-parse', 'HEAD'],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return ''


def _count_commits_since(selfevo_repo: 'Path', pre_spawn_sha: str) -> int:
    """Count commits in selfevo_repo made since pre_spawn_sha.

    Uses git rev-list <pre_spawn_sha>..HEAD so it counts commits regardless
    of whether the subagent or bridge auto-push did the actual git push.
    Returns 0 on any error or if pre_spawn_sha is empty.
    """
    if not pre_spawn_sha:
        return 0
    import subprocess as _sp_cnt
    try:
        r = _sp_cnt.run(
            ['git', '-c', f'safe.directory={selfevo_repo}', '-C', str(selfevo_repo),
             'rev-list', '--count', f'{pre_spawn_sha}..HEAD'],
            capture_output=True, text=True,
        )
        n = r.stdout.strip()
        if r.returncode == 0 and n.isdigit():
            return int(n)
    except Exception:
        pass
    return 0



def _changed_files_and_violations(repo_root: 'Path', base_sha: str) -> 'tuple[list[str], list[str], list[str], str]':
    """Compute the full changed-file set of ``base_sha..HEAD`` and classify its surface.

    #678 F1/F3: returns ``(files_changed, blocked_pattern_violations,
    mutation_violations, tier)`` for ALL commits since ``base_sha`` (the pre-spawn
    SHA), so it reflects the initial subagent commit(s) AND every subsequent
    repair-turn commit. The gate decision recomputes this immediately before it
    decides whether to integrate — a repair subagent that edits a deny-set
    ``nanobot/`` file or drops a secret-shaped file must be caught even though the
    first commit was clean. On any git failure returns ``([], [], [], 'script')``
    — the caller keeps the last-known lists rather than silently treating a broken
    diff as "clean".

    ``blocked_pattern_violations`` are secret/lockfile/.git filename matches
    (``_BLOCKED_FILE_PATTERNS``); ``mutation_violations`` are edits outside both
    the script surface (``_ALLOWED_PATH_PREFIXES``) and the operator-approved
    runtime slice, plus any deny-set hit; ``tier`` is ``'script'`` or ``'runtime'``
    (#812 — runtime-slice cycles are gated to a promotion candidate, not merged).
    """
    import subprocess as _sp
    git = _git_cmd(repo_root)
    try:
        diff = _sp.run(git + ['diff', '--name-only', base_sha, 'HEAD'], capture_output=True, text=True)
    except Exception:
        return [], [], [], 'script'
    if diff.returncode != 0:
        return [], [], [], 'script'
    files_changed = [f for f in diff.stdout.splitlines() if f.strip()]
    # #812: two-tier classification (script vs operator-approved runtime slice).
    blocked, mutation, tier = _classify_mutation_surface(files_changed)
    # #1342: skill layout/frontmatter/duplicate hygiene — same hard-block list as
    # the surface violations, so a malformed or duplicate skill never integrates.
    mutation = mutation + _gate._skill_hygiene_violations(repo_root, base_sha, files_changed)
    # ADR-022: AGENTS.md is commit-permitted only as repository layout — the
    # staged HEAD must stay within the policy's line and heading bounds
    # (#1750: a ratchet against base_sha once HEAD is already non-compliant).
    mutation = mutation + _gate._agents_md_scope_violations(repo_root, base_sha, files_changed)
    # #1768 Part 1: the executor is not the curator — memory/ and lessons/ may
    # only be added to, never deleted, renamed, or shrunk (memory/HISTORY.md
    # line removal). The curator's own commit path (_pickup_staged_promotions)
    # validates only via _validate_mutation_surfaces and never reaches this
    # function, so it is unaffected.
    mutation = mutation + _gate._memory_lessons_append_only_violations(repo_root, base_sha, files_changed)
    return files_changed, blocked, mutation, tier


def _record_diary_fitness_marker(
    state_dir: 'Path', cycle_id: str, *, reads: list[dict] | None = None, wrote: bool = False,
) -> dict:
    """Record one diary-fitness row and make failures observable.

    Pre-spawn terminal paths have no executor manager/read list, but they are
    still completed cycles. They use an empty read list here; executor paths
    pass their collected reads. The writer remains non-blocking, while a
    missing row leaves a cycle-ledger error and a visible diagnostic instead
    of being mistaken for ``diary_read=False``.
    """
    try:
        from nanobot.runtime.diary_fitness import record_cycle_diary_read

        row = record_cycle_diary_read(
            state_dir, cycle_id=cycle_id, reads=reads or [], wrote=wrote,
        )
        if row:
            return row
        reason = "writer returned no row"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
    message = f"diary-fitness: cycle {cycle_id} marker failed: {reason}"
    print(message)
    append_event(
        state_dir,
        {
            "phase": "diary_fitness_error",
            "cycle_id": cycle_id,
            "reason": reason,
        },
    )
    return {}


def _write_post_cycle_censuses(state_dir: 'Path', selfevo_repo: 'Path') -> None:
    """Report-only, harness-side censuses written every cycle. Never a gate
    input, never written by the loop.

    - #1342: zero-read skill census (``state/demand/skill_census.json``).
    - #1768 Part 2: zero-citation lesson census
      (``state/demand/lesson_census.json``) — the lesson-side sibling, same
      fail-open contract; not gated on whether THIS cycle integrated, since
      the census reads the citation-scan ledger directly, not this cycle's
      own commit.
    - ADR-028 rule 5 (#1812): diary read-rate census
      (``state/demand/diary_read_rate.json``) — same fail-open, every-cycle
      contract as the two above.
    - ADR-011 rule 3 (#1825): trajectory report
      (``state/demand/trajectory_report.json``) — task-shape concentration
      and target in-degree concentration over a rolling window, same
      fail-open, every-cycle contract. Report only: see
      ``nanobot.runtime.trajectory``'s module docstring and
      ``tests/test_trajectory_report_never_gates.py`` for the structural
      test that keeps this call the ONLY caller.
    - ADR-031 rule 7 (#1852): planning-overhead census
      (``state/demand/planning_overhead.json``) — the ratio of planning
      ticks to total ticks, same fail-open, every-cycle contract; reads the
      sidecar :func:`_run_planning_session` and the overhead-recording call
      right after the single-candidate ``_evaluate_candidate`` already
      wrote, never this cycle's own state directly.
    - #1857: skill-read-rate census (``state/demand/skill_read_rate.json``)
      — same fail-open, every-cycle contract as ADR-028 rule 5's diary
      read-rate census, reading the SAME ``skill_fitness/cycle_scans.jsonl``
      :meth:`SubagentManager.collect_skill_reads` already writes (#939 Part
      C / #1666), not a second, parallel counter.

    Extracted to one call site so both writers are exercised together by a
    single, direct unit test (``tests/test_bridge_post_cycle_censuses.py``)
    instead of only being reachable through a full, untestable cycle run —
    same as every other helper ``_evaluate_candidate`` calls here. Fail-open:
    each writer is already fail-open internally; guarded again here so a
    census write error can never interrupt the cycle it is reporting on.
    """
    try:
        from nanobot.runtime.skill_fitness import write_zero_read_census
        write_zero_read_census(state_dir, selfevo_repo)
    except Exception:
        pass
    try:
        from nanobot.runtime.lesson_v2 import write_lesson_citation_census
        write_lesson_citation_census(state_dir)
    except Exception:
        pass
    try:
        from nanobot.runtime.diary_fitness import write_diary_read_rate
        write_diary_read_rate(state_dir)
    except Exception:
        pass
    try:
        from nanobot.runtime.trajectory import write_trajectory_report
        write_trajectory_report(state_dir, selfevo_repo)
    except Exception:
        pass
    try:
        from nanobot.runtime.planning_fitness import write_planning_overhead_rate
        write_planning_overhead_rate(state_dir)
    except Exception:
        pass
    try:
        from nanobot.runtime.skill_fitness import write_skill_read_rate
        write_skill_read_rate(state_dir)
    except Exception:
        pass


def _check_test_weakening(repo_root: 'Path', base_sha: str) -> 'tuple[bool, list[str], list[str]]':
    """#1119: run the deterministic test-weakening detector for ``base_sha..HEAD``.

    Thin bridge-side wrapper around :func:`nanobot.runtime.test_guard.evaluate`
    — same recompute discipline as :func:`_changed_files_and_violations`
    (called at the same points: initial commit, every repair retry, and the
    final pre-gate recompute), so a repair turn that itself weakens a test
    (or CURES a previously-flagged weakening) is caught on the very next gate
    re-run. Returns ``(blocked, hard_violations, soft_signals)``. Fail-open:
    on any unexpected error returns ``(False, [], [])`` — a detector bug must
    never block an otherwise-clean cycle.
    """
    try:
        verdict = _evaluate_test_weakening(repo_root, base_sha, 'HEAD')
        return (
            bool(verdict.get('blocked')),
            list(verdict.get('hard_violations') or []),
            list(verdict.get('soft_signals') or []),
        )
    except Exception:
        return False, [], []


def _diff_against_remote_touches_only(repo_root: 'Path', remote_ref: str, allowed: 'set[str]') -> bool:
    """Return True iff every file WE added on top of ``remote_ref`` is in ``allowed``.

    #678 F5/F6: several bookkeeping code paths (memory
    archiver, structured lesson) commit and ``git push origin main`` directly,
    with NO smoke gate at all. This is the only thing standing between those
    paths and an unconstrained push — it must be checked immediately before each
    such push. Returns False (refuse to push) on any git failure, or when there
    is nothing to push, or when the diff touches anything outside ``allowed`` —
    fail closed in every ambiguous case.

    #1381: the diff is ``remote_ref...HEAD`` (from the merge base), i.e. the
    files our local commits changed. The former two-point ``remote_ref HEAD``
    diff also listed every file upstream changed since we last caught up, so
    the moment anything landed on ``origin/main`` the guard read upstream's
    work as ours and refused every bookkeeping push from then on — three
    structured-error commits stranded on the live workspace on 2026-09-06.
    """
    import subprocess as _sp
    git = _git_cmd(repo_root)
    try:
        diff = _sp.run(git + ['diff', '--name-only', f'{remote_ref}...HEAD'], capture_output=True, text=True)
    except Exception:
        return False
    if diff.returncode != 0:
        return False
    changed = [f.strip() for f in diff.stdout.splitlines() if f.strip()]
    if not changed:
        return False
    return all(f in allowed for f in changed)


#: #1709: allowlist of stderr fragments that mark a ``git push`` failure as a
#: TRANSIENT connection/handshake fault, worth retrying, rather than a real
#: rejection. Checked ONLY on ``rc=128`` (git's own "fatal" exit code for
#: connection/transport failures; a non-fast-forward rejection is rc=1). A
#: fragment naming the CAUSE of a genuine rejection is never added here even
#: if it happens to share the word "rejected" with a network message —
#: membership is a positive allowlist match, not the absence of a denylist
#: word, so an unrecognised stderr is never transient by default.
_PUSH_TRANSIENT_STDERR_PATTERNS = (
    "could not read from remote repository",
    "please make sure you have the correct access rights",
    "could not resolve host",
    "connection timed out",
    "connection reset by peer",
    "failed to connect to",
    "the remote end hung up unexpectedly",
    "network is unreachable",
    "temporary failure in name resolution",
    "operation timed out",
    "early eof",
    "rpc failed",
    "recv failure",
    "ssl_read:",
    "handshake failure",
)

#: #1709: explicit denylist checked BEFORE the allowlist above — a
#: non-fast-forward or a hook-declined push is never transient no matter what
#: else its stderr contains; retrying either would just reproduce the same
#: rejection instead of recording it.
_PUSH_NON_TRANSIENT_STDERR_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "stale info",
    "hook declined",
    "pre-receive hook declined",
)

#: #1709: bounded retry count for a transient push failure (3 total
#: attempts: 1 original + 2 retries), matching the executor's own retry
#: convention. Backoff (seconds) waited BEFORE attempts 2 and 3.
_PUSH_MAX_ATTEMPTS = 3
_PUSH_RETRY_BACKOFF_SECONDS = (2.0, 5.0)


def _is_transient_push_error(returncode: int, stderr: str) -> bool:
    """#1709: is this ``git push`` failure a connection/handshake fault worth
    retrying, rather than a real rejection?

    Fail-closed classification: only ``rc=128`` is even considered (a
    non-fast-forward or hook-declined push exits 1, not 128), the denylist in
    :data:`_PUSH_NON_TRANSIENT_STDERR_MARKERS` is checked first and always
    wins, and the remaining stderr must match one of the explicit fragments
    in :data:`_PUSH_TRANSIENT_STDERR_PATTERNS`. An unrecognised ``rc=128``
    stderr is NOT transient — retrying an unclassified fatal error would only
    delay recording the real outcome, never fix it.
    """
    if returncode != 128:
        return False
    lowered = (stderr or "").lower()
    if any(marker in lowered for marker in _PUSH_NON_TRANSIENT_STDERR_MARKERS):
        return False
    return any(pattern in lowered for pattern in _PUSH_TRANSIENT_STDERR_PATTERNS)


def _push_main_or_report(
    git: list,
    label: str,
    state_dir: 'Path | None' = None,
    refspec: str = 'main',
) -> bool:
    """#1381: ``git push origin main`` for the ungated bookkeeping paths, with
    the result on the journal AND, when rejected, a ``workspace_sync`` ledger
    row (``action: push_rejected``). Their pushes used to be fire-and-forget,
    so a non-fast-forward rejection (local ``main`` behind ``origin/main``)
    left the commit stranded with no trace — the same silence as a push that
    never ran, which is how #1381 went unnoticed. Returns True iff the push
    succeeded; callers print their success line only then."""
    import subprocess as _sp_push
    detail = ''
    try:
        push = _sp_push.run(git + ['push', 'origin', refspec], capture_output=True, text=True, timeout=_GIT_SYNC_TIMEOUT)
        if push.returncode == 0:
            return True
        tail = (push.stderr or push.stdout or '').strip().splitlines()[-1:] or ['']
        detail = f'rc={push.returncode}: {tail[0][:200]}'
    except Exception as exc:
        detail = f'{type(exc).__name__}: {exc}'[:200]
    print(f'{label}: push origin {refspec} rejected ({detail})')
    if state_dir is not None:
        try:
            append_event(Path(state_dir), {
                'phase': 'workspace_sync', 'action': 'push_rejected', 'label': label, 'detail': detail,
            })
        except Exception:
            pass
    return False


def _executor_model_for_request(req: dict, request_id: str, base_model: str, state_dir: 'Path') -> str:
    """#1387: the model the executor sends for THIS request.

    ``base_model`` is ``resolve_model('executor', ...)``. When the request
    serves a demand whose escalation marker names this cycle, the marker's
    model replaces it — on the same litellm route (``model_registry.route_like``:
    a bare gateway name substituted wholesale was sent as a Google call to the
    gateway and 404'd). The producer now records the routed value too
    (``demand.escalation_model``); this keeps repairing markers written before
    that. The substitution is printed so the journal names both strings.
    Fail-open: any error returns ``base_model`` — and says so.
    """
    try:
        if not _request_serves_demand(req):
            return base_model
        demand_id = str(req.get('task', '')).split('Serves: demand ', 1)[-1].splitlines()[0].strip()
        cycle_id = str(req.get('cycle_id') or request_id)
        marker = demand._escalation_marker(state_dir, demand_id)
        if not (marker and marker.get('cycle_id') == cycle_id and marker.get('model')):
            return base_model
        escalated = route_like(base_model, str(marker['model']))
        print(f'bridge: escalation override for {demand_id}: model={escalated} (marker={marker["model"]}, base={base_model})')
        return escalated
    except Exception as exc:
        print(f'bridge: escalation marker unreadable ({type(exc).__name__}: {exc}); executor keeps model={base_model}')
        return base_model


def _safe_ref_id(cycle_id: str) -> str:
    """Sanitize a cycle_id into a safe git ref component (branch/tag name).

    Shared by ``_setup_cycle_branch`` (branch names) and the #721 tag helpers
    (tag names) — both need the same character restriction and length cap.
    """
    import re as _re_ref

    return _re_ref.sub(r'[^A-Za-z0-9._-]', '-', str(cycle_id or 'unknown'))[:80]


def _setup_cycle_branch(
    repo_root: 'Path', cycle_id: str, state_dir: 'Path | None' = None,
    reuse_existing_branch: bool = False,
) -> dict:
    """Isolate the upcoming subagent run on a branch off ``origin/main`` --
    or, when ``reuse_existing_branch`` is True, on its OWN already-existing
    ``selfevo/cycle-<cycle_id>`` branch, keeping whatever commits are
    already on it.

    Implements R8/R9 of docs/specs/subagent-bridge/spec.md: the subagent commits
    against ``selfevo/cycle-<cycle_id>``, never directly against ``main``, so a
    self-push (or a bridge crash mid-run) can only ever publish the cycle
    branch — never ``origin/main``.

    ADR-035 keep-work (#1942 B2): a *kept* ``open_increment`` is resumed by
    calling this with the SAME ``cycle_id`` the interrupted attempt used
    (bridge.py routes it in via ``_run_planning_session``'s
    ``resume_cycle_id``) and ``reuse_existing_branch=True``. The branch this
    computes is then already checked out with its checkpoint commits still
    on it; ``git checkout <branch>`` reuses that ref as-is. Only *edit* and
    *delete* (and every ordinary, non-resumed cycle) take the ``-B`` path
    below, which force-resets the branch pointer to ``origin/main`` -- ADR
    text: "the branch is never reset to main for a kept increment. Only
    edit or delete may start from main".

    D4 (ADR-035 Test Contract, external review finding #4): ``keep`` NEVER
    falls through to the ``-B`` path, whatever goes wrong with the reuse.
    A missing branch (pruned, fresh clone) stops the attempt with reason
    ``resume_branch_missing`` rather than silently starting a fresh cycle
    off ``origin/main`` as if nothing was being resumed. A branch that
    exists but fails to check out (e.g. a rejecting ``post-checkout``
    hook) stops with reason ``resume_checkout_failed`` -- falling back to
    ``-B`` here would force-reset the very branch the keep decision was
    meant to preserve, discarding its checkpoints.

    The #877 line switch that used to live here (branch the cycle off a
    stronger dormant sha when ``CycleArchive.stalled()`` said the line had
    stalled) was retired in #1225: its input, ``goals/cycle_archive.json``,
    lost its only writer with the coordinator (#916/#923), froze on
    2026-08-21T23:00:58Z with 200 entries all at reward 1.0 against a
    ``< 0.8`` rule, and ``tree.json`` records 0 switches ever. The cycle
    always branches off the real ``origin/main`` now. The integrate-side
    base-surface gate that guarded a switched base stays as defence in depth.

    Returns ``{"ok": bool, "branch": str, "main_sha": str,
    "origin_main_sha": str, "reason": str | None}``. ``main_sha`` is the
    BASE this cycle branched from and ``origin_main_sha`` the ``origin/main``
    tip observed at setup time — equal since #1225; both kept so the
    caller's out-of-band-drift detection and the integration push's
    force-with-lease value read the same field they always did.
    ``reason`` is set only when ``ok`` is False, e.g. ``"repo_missing"``,
    ``"not_a_git_repo"``, ``"dirty_tree"``, ``"fetch_failed"``, ``"checkout_failed"``.
    ``state_dir`` defaults to the module-level ``STATE_DIR`` when omitted
    (existing callers/tests are unaffected). Never raises — git/subprocess
    failures degrade to a blocked result.
    """
    import subprocess as _sp_setup

    safe_cycle_id = _safe_ref_id(cycle_id)
    branch = f'selfevo/cycle-{safe_cycle_id}'

    if not repo_root.is_dir():
        return {'ok': False, 'branch': branch, 'main_sha': '', 'origin_main_sha': '', 'reason': 'repo_missing'}

    git = _git_cmd(repo_root)
    try:
        status = _sp_setup.run(git + ['status', '--porcelain'], capture_output=True, text=True)
    except Exception:
        return {'ok': False, 'branch': branch, 'main_sha': '', 'origin_main_sha': '', 'reason': 'not_a_git_repo'}
    if status.returncode != 0:
        return {'ok': False, 'branch': branch, 'main_sha': '', 'origin_main_sha': '', 'reason': 'not_a_git_repo'}
    if status.stdout.strip():
        return {'ok': False, 'branch': branch, 'main_sha': '', 'origin_main_sha': '', 'reason': f'dirty_tree\n{status.stdout.strip()}'}

    try:
        fetch = _sp_setup.run(git + ['fetch', 'origin', 'main'], capture_output=True, text=True)
    except Exception:
        fetch = None
    if fetch is None or fetch.returncode != 0:
        return {'ok': False, 'branch': branch, 'main_sha': '', 'origin_main_sha': '', 'reason': 'fetch_failed'}

    main_sha = _sp_setup.run(git + ['rev-parse', 'origin/main'], capture_output=True, text=True).stdout.strip()

    # The cycle branches off the real origin/main. The #877 line switch that
    # could override `base` here was retired in #1225 (see the docstring).
    base = main_sha
    _sd = state_dir if state_dir is not None else STATE_DIR

    if reuse_existing_branch:
        exists = _sp_setup.run(
            git + ['rev-parse', '--verify', '--quiet', branch], capture_output=True, text=True,
        ).returncode == 0
        if not exists:
            # D4: never a silent fresh start -- this IS the failure, reported
            # as such, not papered over by branching a new one off main.
            return {
                'ok': False, 'branch': branch, 'main_sha': base, 'origin_main_sha': main_sha,
                'reason': 'resume_branch_missing',
            }
        reuse_checkout = _sp_setup.run(git + ['checkout', branch], capture_output=True, text=True)
        if reuse_checkout.returncode != 0:
            # D4: never fall back to `-B` here -- that would force-reset the
            # very branch this keep decision was meant to preserve.
            return {
                'ok': False, 'branch': branch, 'main_sha': base, 'origin_main_sha': main_sha,
                'reason': 'resume_checkout_failed',
            }
    else:
        checkout = _sp_setup.run(git + ['checkout', '-B', branch, base], capture_output=True, text=True)
        if checkout.returncode != 0:
            return {'ok': False, 'branch': branch, 'main_sha': base, 'origin_main_sha': main_sha, 'reason': 'checkout_failed'}

    # #830: bound leaked cycle branches. Integrated ones are removed by
    # _cleanup_cycle_branch, but forensic (gate-failed/blocked) branches were
    # never pruned and grew one-per-failed-cycle. Prune now that we sit on the
    # fresh branch; best-effort so a prune failure never blocks the cycle.
    _prune_stale_cycle_branches(repo_root, state_dir=_sd)

    return {
        'ok': True, 'branch': branch, 'main_sha': base, 'origin_main_sha': main_sha, 'reason': None,
        # Reaching here means whichever branch above (reuse or fresh `-B`)
        # succeeded -- every failure path already returned early.
        'resumed': bool(reuse_existing_branch),
    }


def _integrate_cycle_to_main(
    repo_root: 'Path', cycle_branch: str, main_sha_before: str,
    expected_origin_main: 'str | None' = None,
    cycle_id: 'str | None' = None,
    task_title: 'str | None' = None,
    demand_id: 'str | None' = None,
) -> dict:
    """Merge a green cycle branch into ``main`` and push — the ONLY way ``origin/main`` advances.

    Implements R12/R14 of docs/specs/subagent-bridge/spec.md: ``--no-ff`` merge of
    the cycle HEAD onto ``main`` reset to ``main_sha_before``, then push. Any
    failure (merge conflict, rejected push) leaves ``main`` reset back to
    ``main_sha_before`` — ``origin/main`` is never left in a half-merged state.

    #877: the push always uses ``--force-with-lease=main:<lease>`` rather
    than a plain push. ``expected_origin_main`` — when omitted, defaults to
    ``main_sha_before`` (the pre-#877 caller shape: identical outcome to a
    plain push, since a fast-forward IS exactly what a matching-lease
    force-with-lease produces) — should be the REAL ``origin/main`` sha
    observed right before this cycle began. That distinction only matters
    when the cycle branched off an ANCESTOR via a #877 line switch: there
    ``main_sha_before`` is the switched-to ancestor, not the current
    ``origin/main``, so a plain push (or a lease matching the ancestor)
    would always be rejected as a non-fast-forward. Passing the true prior
    ``origin/main`` sha as ``expected_origin_main`` makes the rewrite an
    atomic compare-and-swap: it succeeds for exactly this one intentional
    line switch while still rejecting any OTHER concurrent origin/main
    movement (out-of-band race safety, #846 — see ``_detect_out_of_band_main``,
    which the caller must also point at ``expected_origin_main``, not
    ``main_sha_before``, for the same reason).

    ADR-035 keep-work architect resolution (#1942 B2): ``cycle_id``, when
    given, is written into the merge commit's BODY as a
    ``Selfevo-Cycle: <id>`` trailer (:data:`commit_markers.
    MERGE_TRAILER_CYCLE_KEY`) -- the SUBJECT stays exactly
    ``"merge: integrate <cycle_branch>"``, unchanged, since several
    readers (``scripts/revert_cycles.py``'s ``MERGE_SUBJECT_RX``, this
    file's own novelty-pressure filter, ``scripts/measure_package_1903.py``,
    both dashboard generators) match it verbatim.

    Returns ``{"ok": bool, "main_sha_after": str, "reason": str | None}``.
    """
    import subprocess as _sp_int

    git = _git_cmd(repo_root)
    base = main_sha_before or 'origin/main'

    # #828: force the shared checkout onto the CYCLE BRANCH's committed tip with a
    # clean tree BEFORE moving to main. Some subagents run `git checkout ...` / other
    # git ops mid-cycle despite the branch-discipline rule, leaving the tree dirty
    # (and occasionally moving HEAD off the cycle branch). Without this, a dirty tree
    # makes `git checkout -B main` refuse to overwrite local modifications and return
    # checkout_main_failed — silently discarding the committed, gate-passing cycle
    # work (observed 8x/24h once a capable model started producing integrable work).
    # Checking out ``cycle_branch`` BY NAME (not a bare HEAD-relative reset) also
    # guarantees we integrate the real committed deliverable regardless of where a
    # misbehaving subagent left HEAD (#828 review). SAFE: the deliverable is COMMITTED
    # on ``cycle_branch``; only non-deliverable stray tree changes are cleared.
    co_cycle = _sp_int.run(git + ['checkout', '-f', cycle_branch], capture_output=True, text=True)
    if co_cycle.returncode != 0:
        return {'ok': False, 'main_sha_after': main_sha_before, 'reason': 'checkout_cycle_failed'}
    _sp_int.run(git + ['clean', '-fd'], capture_output=True)

    checkout_main = _sp_int.run(git + ['checkout', '-B', 'main', base], capture_output=True, text=True)
    if checkout_main.returncode != 0:
        return {'ok': False, 'main_sha_after': main_sha_before, 'reason': 'checkout_main_failed'}

    # ADR-035 keep-work architect resolution (#1942 B2): the merge commit
    # describes itself. SUBJECT stays exactly "merge: integrate
    # <cycle_branch>" -- unchanged, since scripts/revert_cycles.py's
    # MERGE_SUBJECT_RX, this file's own novelty-pressure filter,
    # scripts/measure_package_1903.py, and both dashboard generators all
    # match it verbatim. BODY carries the task title as a human-readable
    # paragraph plus three trailers (Selfevo-Cycle, Selfevo-Task,
    # Selfevo-Demand) for automated readers -- self_dedup evidence
    # (llm_proposer._latest_non_residual_commit_for_path) reads the
    # Selfevo-Task trailer for a NEW merge, falling back to merge^2 (the
    # cycle branch tip's own last non-checkpoint commit) only for an OLD
    # merge that predates this trailer.
    from nanobot.runtime.commit_markers import (
        MERGE_TRAILER_CYCLE_KEY, sanitize_trailer_value,
    )
    _merge_body_lines: 'list[str]' = []
    # pG review (0cf0a6f7): the body PARAGRAPH may run up to 500 chars
    # (human-readable prose), but the Selfevo-Task TRAILER is a trailer
    # like any other and must stay within the same 120-char cap
    # (_TRAILER_VALUE_MAX_LEN) as Selfevo-Cycle/Selfevo-Demand -- reusing
    # the 500-char paragraph value there let an over-length title corrupt
    # the trailer block's own size contract.
    _clean_title = sanitize_trailer_value(task_title, max_len=500) if task_title else ''
    _task_trailer_value = sanitize_trailer_value(task_title) if task_title else ''
    if _clean_title:
        _merge_body_lines.append(_clean_title)
        _merge_body_lines.append('')
    if cycle_id:
        _merge_body_lines.append(f'{MERGE_TRAILER_CYCLE_KEY}: {sanitize_trailer_value(cycle_id)}')
    if _task_trailer_value:
        _merge_body_lines.append(f'Selfevo-Task: {_task_trailer_value}')
    if demand_id:
        _merge_body_lines.append(f'Selfevo-Demand: {sanitize_trailer_value(demand_id)}')
    _merge_cmd = git + ['merge', '--no-ff', cycle_branch, '-m', f'merge: integrate {cycle_branch}']
    if _merge_body_lines:
        _merge_cmd += ['-m', '\n'.join(_merge_body_lines)]
    merge = _sp_int.run(
        _merge_cmd,
        capture_output=True, text=True,
    )
    if merge.returncode != 0:
        _sp_int.run(git + ['merge', '--abort'], capture_output=True)
        _sp_int.run(git + ['reset', '--hard', base], capture_output=True)
        return {'ok': False, 'main_sha_after': main_sha_before, 'reason': 'merge_conflict'}

    # #828 review: a `--no-ff` merge of a cycle branch with real commits ALWAYS
    # creates a merge commit, so HEAD advances past ``base``. If HEAD is still at
    # ``base`` here, ``cycle_branch`` had nothing to integrate (e.g. a misbehaving
    # subagent committed OFF the cycle branch) — fail loudly rather than push a
    # no-op and falsely report the cycle as integrated with ``main`` unchanged.
    _post_merge = _sp_int.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    # Resolve ``base`` to a sha for the comparison — it may be the literal
    # 'origin/main' fallback, which would never equal a resolved HEAD sha and so
    # silently defeat the guard (#828 review LOW). Only fire when both resolve.
    _base_sha = _safe_rev_parse(repo_root, base)
    if _post_merge and _base_sha and _post_merge == _base_sha:
        _sp_int.run(git + ['reset', '--hard', base], capture_output=True)
        return {'ok': False, 'main_sha_after': main_sha_before, 'reason': 'empty_integration'}

    # #877: always force-with-lease (see docstring). A ``None``/falsy lease
    # (e.g. a genuinely first-ever push with no known prior value) falls
    # back to a plain push rather than force-pushing blind.
    _lease_sha = expected_origin_main if expected_origin_main is not None else main_sha_before

    def _do_push() -> '_sp_int.CompletedProcess':
        if _lease_sha:
            return _sp_int.run(
                git + ['push', f'--force-with-lease=main:{_lease_sha}', 'origin', 'main'],
                capture_output=True, text=True,
            )
        return _sp_int.run(git + ['push', 'origin', 'main'], capture_output=True, text=True)

    # #1709: a transient connection/handshake failure (rc=128, an allowlisted
    # stderr fragment — see _is_transient_push_error) gets bounded retries
    # with backoff INSIDE this cycle before anything is declared. A
    # non-fast-forward or hook-declined push is never transient and fails on
    # the first attempt, unchanged from pre-#1709 behavior.
    push = _do_push()
    push_attempts = 1
    while (
        push.returncode != 0
        and _is_transient_push_error(push.returncode, push.stderr)
        and push_attempts < _PUSH_MAX_ATTEMPTS
    ):
        time.sleep(_PUSH_RETRY_BACKOFF_SECONDS[push_attempts - 1])
        push_attempts += 1
        push = _do_push()

    if push.returncode != 0:
        _sp_int.run(git + ['reset', '--hard', base], capture_output=True)
        if _is_transient_push_error(push.returncode, push.stderr):
            # #1709: retries exhausted on a transient class — the WORK did
            # not fail, only the last network hop. cycle_branch is kept
            # (never deleted on this path) for the next cycle's pickup.
            return {
                'ok': False, 'main_sha_after': main_sha_before, 'reason': 'push_pending',
                'push_attempts': push_attempts,
            }
        return {
            'ok': False, 'main_sha_after': main_sha_before, 'reason': 'push_rejected',
            'push_attempts': push_attempts,
        }

    main_sha_after = _sp_int.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    return {
        'ok': True, 'main_sha_after': main_sha_after, 'reason': None,
        'push_attempts': push_attempts, 'push_confirmed': True,
    }


def _detect_out_of_band_main(repo_root: 'Path', main_sha_before: str) -> str:
    """Return origin/main's current sha if it has moved away from
    ``main_sha_before`` OUT OF BAND (#846) — i.e. a push that did not go
    through :func:`_integrate_cycle_to_main`. The bridge loop is serial, so
    within one cycle origin/main can only move via this cycle's own
    integrate; any other movement means the subagent (or something) pushed
    directly, bypassing the gate. Fetches origin/main first. FAIL-OPEN:
    returns '' (no drift) on any error, missing sha, or empty
    ``main_sha_before`` — a detection bug must never block a legitimate
    cycle. A truthy return is a positively-confirmed out-of-band drift."""
    import subprocess as _sp_oob

    if not main_sha_before:
        return ''
    try:
        git = _git_cmd(repo_root)
        # Best-effort: a fetch failure (offline host, transient network) must
        # not stop us from checking whatever origin/main ref is already known
        # locally — the surrounding try/except still fails this whole helper
        # open (returns '') if rev-parse itself then errors.
        _sp_oob.run(git + ['fetch', 'origin', 'main'], capture_output=True, text=True, timeout=30)
        observed = _safe_rev_parse(repo_root, 'origin/main')
        if observed and observed != main_sha_before:
            return observed
        return ''
    except Exception:
        return ''


def _safe_rev_parse(repo_root: 'Path', ref: str) -> str:
    """``git rev-parse <ref>``, returning ``''`` on any failure (never raises)."""
    import subprocess as _sp_rp

    try:
        result = _sp_rp.run(
            _git_cmd(repo_root) + ['rev-parse', ref], capture_output=True, text=True, timeout=10,
        )
        return result.stdout.strip() if result.returncode == 0 else ''
    except Exception:
        return ''


def _cycle_tag_exists(repo_root: 'Path', tag_name: str) -> bool:
    """Return True iff the local tag ``tag_name`` exists. Fail-open (False on any error)."""
    import subprocess as _sp_texist

    try:
        if not repo_root.is_dir():
            return False
        result = _sp_texist.run(
            _git_cmd(repo_root) + ['tag', '--list', tag_name], capture_output=True, text=True, timeout=10,
        )
        return result.returncode == 0 and tag_name in result.stdout.split()
    except Exception:
        return False


def _tag_cycle_pre(repo_root: 'Path', cycle_id: str, main_sha: str) -> None:
    """Tag ``pre-cycle-<id>`` at ``main_sha`` — the pre half of the #721 bracket.

    KB-mined a-evolve pattern (``pre-evo-*``/``evo-*`` version tags): every
    cycle gets a git-native rollback anchor bracketing its mutation, without
    any new storage. LOCAL ONLY — never pushed to origin; ``origin/main``
    only ever advances via ``_integrate_cycle_to_main``'s explicit push.
    Fail-open (a tag failure must never block a cycle); ``-f`` so a retried
    cycle reusing the same ``cycle_id`` overwrites cleanly instead of erroring.
    """
    if not main_sha:
        return
    import subprocess as _sp_tagpre

    try:
        if not repo_root.is_dir():
            return
        _sp_tagpre.run(
            _git_cmd(repo_root) + ['tag', '-f', f'pre-cycle-{_safe_ref_id(cycle_id)}', main_sha],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        pass


def _tag_cycle_post(repo_root: 'Path', cycle_id: str, outcome: str, sha: str | None = None, *, tag_suffix: str | None = None) -> None:
    """Tag ``cycle-<id>-<outcome>`` (or tag_suffix) at the terminal HEAD — the post half of the #721 bracket.

    ``outcome`` should be the same enum value passed to this cycle's
    ``cycle_ledger.record_cycle_outcome`` call — coerced to ``'failed'`` if not
    one of :data:`nanobot.runtime.cycle_ledger.VALID_OUTCOMES`, mirroring that
    function's own coercion so the tag and the ledger row can never disagree.
    ``sha`` defaults to the repo's current HEAD when omitted — used by the
    pre-spawn skip paths, which terminate before any cycle branch exists.
    ``tag_suffix`` allows replacing the outcome in the tag name while leaving
    the ledger outcome intact (e.g., separating skipped-duplicate reasons).
    Fail-open, local-only — see :func:`_tag_cycle_pre`.
    """
    if outcome not in VALID_OUTCOMES:
        outcome = 'failed'
    
    if tag_suffix is None:
        tag_suffix = outcome
        
    import subprocess as _sp_tagpost

    try:
        if not repo_root.is_dir():
            return
        target = sha or _safe_rev_parse(repo_root, 'HEAD')
        if not target:
            return
        _sp_tagpost.run(
            _git_cmd(repo_root) + ['tag', '-f', f'cycle-{_safe_ref_id(cycle_id)}-{tag_suffix}', target],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        pass


def _prune_cycle_tags(repo_root: 'Path', keep_days: int | None = None) -> None:
    """Delete local ``pre-cycle-*``/``cycle-*`` tags older than the retention window (#721).

    Bounded (inspects at most :data:`_PRUNE_TAG_CAP` tags per run) and
    fail-open: any git failure here must never block a bridge cycle.
    Local-only — no tag is ever pushed, so this never touches origin.
    ``keep_days`` defaults to ``CYCLE_TAG_RETENTION_DAYS`` (default 30),
    mirroring ``cycle_ledger``'s own ``CYCLE_LEDGER_RETENTION_DAYS`` pattern.
    """
    import subprocess as _sp_prune
    import time as _time_prune

    if keep_days is None:
        raw = os.environ.get('CYCLE_TAG_RETENTION_DAYS', '').strip()
        try:
            keep_days = max(1, int(raw)) if raw else 30
        except ValueError:
            keep_days = 30

    try:
        if not repo_root.is_dir():
            return
        git = _git_cmd(repo_root)
        listed = _sp_prune.run(
            git + ['tag', '--list', 'pre-cycle-*', 'cycle-*'],
            capture_output=True, text=True, timeout=10,
        )
        if listed.returncode != 0:
            return
        tag_names = [t for t in listed.stdout.splitlines() if t.strip()][:_PRUNE_TAG_CAP]
        if not tag_names:
            return
        cutoff = _time_prune.time() - (keep_days * 86400)
        for tag in tag_names:
            try:
                dated = _sp_prune.run(
                    git + ['log', '-1', '--format=%ct', tag], capture_output=True, text=True, timeout=10,
                )
                ts = int(dated.stdout.strip())
            except Exception:
                continue
            if ts < cutoff:
                _sp_prune.run(git + ['tag', '-d', tag], capture_output=True, text=True, timeout=10)
    except Exception:
        pass


def _cleanup_cycle_branch(repo_root: 'Path', cycle_branch: str) -> bool:
    """Delete a cycle branch after it has been integrated into ``main`` (R15).

    Best-effort: a failed delete is not itself a bridge failure (the branch is
    already merged; a stray local ref is forensically harmless).
    """
    import subprocess as _sp_clean
    try:
        git = _git_cmd(repo_root)
        result = _sp_clean.run(git + ['branch', '-D', cycle_branch], capture_output=True, text=True)
        return result.returncode == 0
    except Exception:
        return False


#: #1709 increment 2: outcomes that resolve a 'push_pending' row. Any of
#: these already present for a cycle_id means that row is done — the next
#: cycle-start boundary must not write a second resolution for it.
_LATE_PUSH_RESOLUTIONS = frozenset({'pushed_late', 'superseded', 'abandoned'})
_MAX_ACTIVE_CYCLE_LEDGER_BYTES = 16 * 1024 * 1024


def _parse_strict_cycle_ledger(raw: bytes) -> list[dict]:
    """Parse the active append-only ledger without turning read errors into emptiness."""
    if len(raw) > _MAX_ACTIVE_CYCLE_LEDGER_BYTES:
        raise ValueError('active cycle ledger exceeds the reconciliation size limit')
    if raw and not raw.endswith(b'\n'):
        raise ValueError('active cycle ledger has an incomplete tail')

    def strict_object(pairs):
        row = {}
        for key, value in pairs:
            if key in row:
                raise ValueError('duplicate cycle-ledger object key')
            row[key] = value
        return row

    rows = []
    for line in raw.splitlines():
        row = json.loads(line, object_pairs_hook=strict_object)
        if not isinstance(row, dict):
            raise ValueError('cycle-ledger row is not an object')
        rows.append(row)
    return rows


def _reconcile_pending_integration_checkpoint(
    repo_root: 'Path', state_dir: 'Path', *, cycle_id: str, branch: str,
    base_sha: str, ledger_rows: list[dict],
) -> tuple[bool, str | None]:
    """Settle a lost push response only when the active integration is proven remote.

    The return flag means a matching integration checkpoint exists, so callers
    must not fall through to the legacy late-push retry path even when evidence
    is incomplete. Success uses existing phase and owner close APIs; this path
    never performs a merge, push, or local checkout alignment.
    """
    from nanobot.runtime import intent_journal, phase_checkpoint

    try:
        pending_rows = [
            row for row in ledger_rows
            if isinstance(row, dict) and row.get('phase') == 'outcome'
            and row.get('cycle_id') == cycle_id and row.get('outcome') == 'push_pending'
        ]
        resolutions = [
            row for row in ledger_rows
            if isinstance(row, dict) and row.get('phase') == 'outcome'
            and row.get('cycle_id') == cycle_id and (
                row.get('outcome') in _LATE_PUSH_RESOLUTIONS
                or row.get('outcome') == 'partial' and row.get('reason') == 'service_only'
            )
        ]
        if len(pending_rows) != 1 or resolutions:
            print(
                'bridge: integration checkpoint reconciliation held: '
                f'expected one unresolved push_pending row, found {len(pending_rows)} '
                f'with {len(resolutions)} resolution(s)'
            )
            return True, None
        pending_row = pending_rows[0]
        checkpoint_mode = pending_row.get('checkpoint_mode')
        pending_owner_id = pending_row.get('checkpoint_owner_id')
        if pending_row.get('branch') != branch or pending_row.get('main_sha_before') != base_sha.lower():
            print('bridge: integration checkpoint reconciliation held: pending branch/base mismatch')
            return True, None
        snapshot = intent_journal.read_route_parent_state(state_dir, 'bridge.cycle')
        if checkpoint_mode == 'legacy':
            if pending_owner_id is not None:
                return True, None
            if snapshot is not None and snapshot.route_status == 'active' and snapshot.parent_started:
                # A started owner has independent recovery authority; do not
                # replay this unowned legacy row through that active lifecycle.
                return True, None
            return False, None
        if checkpoint_mode != 'checkpointed' or snapshot is None:
            return True, None
        if pending_owner_id != snapshot.owner_id:
            return True, None
        checkpoint = phase_checkpoint.load_checkpoint(state_dir, owner_id=snapshot.owner_id)
        checkpoint_matches_row = bool(
            checkpoint is not None and checkpoint.cycle_id == cycle_id
            and checkpoint.phase == 'integration'
            and (checkpoint.branch, checkpoint.base_sha) == (branch, base_sha.lower())
        )
        if not checkpoint_matches_row and (
            checkpoint is not None or snapshot.parent_started
            or snapshot.phase_receipts or snapshot.has_attempt_evidence
        ):
            # Existing owner/checkpoint history with no matching integration
            # identity is uncertain, not evidence for a legacy retry.
            return True, None
        if checkpoint_mode != 'legacy' and not checkpoint_matches_row:
            return True, None
        if snapshot.route_status == 'active' and snapshot.parent_started:
            # An incomplete active owner can belong to an unrelated pending
            # row; never let legacy retry logic run through that ambiguity.
            if checkpoint_mode == 'legacy' and not checkpoint_matches_row:
                return True, None
            if checkpoint is None:
                return True, None
            if (
                checkpoint.status not in {'running', 'complete'}
                or checkpoint.cycle_id != cycle_id or checkpoint.phase != 'integration'
                or (checkpoint.branch, checkpoint.base_sha) != (branch, base_sha.lower())
            ):
                return True, None
        elif (
            checkpoint is None or checkpoint.cycle_id != cycle_id
            or checkpoint.phase != 'integration' or checkpoint.status != 'complete'
            or (checkpoint.branch, checkpoint.base_sha) != (branch, base_sha.lower())
        ):
            if checkpoint_mode == 'legacy' and not snapshot.parent_started and not snapshot.phase_receipts:
                return False, None
            return True, None
        if checkpoint.status == 'running' and snapshot.route_status != 'active':
            return True, None
        phases = ('post_execution', 'smoke_gate', 'integration')
        phase_rows = [item for item in snapshot.phase_receipts if item[0] == cycle_id]
        if (
            not snapshot.parent_started or snapshot.no_execution_receipt is not None
            or snapshot.active_operation_id is not None or snapshot.has_unresolved_attempts
            or len(phase_rows) != len(snapshot.phase_receipts)
            or tuple(item[1] for item in phase_rows) not in (phases[:2], phases)
        ):
            return True, None
        phase_heads = {item[1]: item[2] for item in phase_rows}
        post_execution_head = phase_heads.get('post_execution')
        if (
            phase_heads.get('smoke_gate') != checkpoint.head_sha
            or not post_execution_head
            or post_execution_head != checkpoint.memos.get('post_execution_head_sha')
            or checkpoint.memos.get('smoke_gate_receipt') != {
                'passed': True, 'tested_head': checkpoint.head_sha.lower(),
            }
        ):
            return True, None
        observed_phases = tuple(item[1] for item in phase_rows)
        if checkpoint.status == 'running' and observed_phases != phases[:2]:
            return True, None
        if checkpoint.status == 'complete' and (
            observed_phases != phases
            and not (snapshot.route_status == 'active' and observed_phases == phases[:2])
        ):
            return True, None
        if any(item[2] not in {post_execution_head, checkpoint.head_sha} for item in phase_rows):
            return True, None

        import subprocess as _sp_reconcile
        if post_execution_head != checkpoint.head_sha:
            descendant = _sp_reconcile.run(
                _git_cmd(repo_root) + [
                    'merge-base', '--is-ancestor', post_execution_head, checkpoint.head_sha,
                ], capture_output=True, text=True, timeout=10,
            )
            if descendant.returncode != 0:
                return True, None
        run_git = _sp_reconcile.run
        git = _git_cmd(repo_root)
        fetched = run_git(
            git + [
                'fetch', '--no-tags', 'origin',
                '+refs/heads/main:refs/remotes/origin/main',
            ], capture_output=True, text=True, timeout=30,
        )
        if fetched.returncode != 0:
            return True, None
        remote_main = _safe_rev_parse(repo_root, 'origin/main')
        if not remote_main:
            return True, None

        if checkpoint.status == 'running':
            main_sha = phase_checkpoint.verify_remote_integration(
                repo_root, cycle_id=cycle_id, branch=branch, base_sha=base_sha,
                cycle_head_sha=checkpoint.head_sha, main_sha=remote_main,
            )
            local_main = _safe_rev_parse(repo_root, 'refs/heads/main')
            checkout = run_git(
                git + ['symbolic-ref', '--quiet', '--short', 'HEAD'],
                capture_output=True, text=True, timeout=10,
            )
            status = run_git(
                git + ['status', '--porcelain', '--untracked-files=all'],
                capture_output=True, text=True, timeout=10,
            )
            if (
                local_main not in {base_sha.lower(), main_sha}
                or checkout.returncode != 0 or checkout.stdout.strip() != 'main'
                or status.returncode != 0 or status.stdout.strip()
            ):
                return True, None
            completed = phase_checkpoint.complete_remote_integration(
                state_dir, owner_id=snapshot.owner_id, cycle_id=cycle_id,
                branch=branch, base_sha=base_sha.lower(), head_sha=checkpoint.head_sha,
                main_sha=main_sha, repo_root=repo_root,
            )
            phase_heads['integration'] = completed.head_sha
        else:
            completed = phase_checkpoint.verify_completed_remote_integration(
                state_dir, owner_id=snapshot.owner_id, cycle_id=cycle_id,
                main_sha=remote_main, repo_root=repo_root,
            )
            main_sha = completed.memos.get('integration_main_sha')
            phase_heads['integration'] = completed.head_sha

        if 'integration' not in {item[1] for item in phase_rows}:
            intent_journal.consume_bridge_cycle_phase(
                state_dir, snapshot.owner_id, cycle_id=cycle_id, phase='integration',
                checkpoint_head_sha=completed.head_sha, checkpoint_status='complete',
            )
        if snapshot.route_status == 'active':
            if not intent_journal.close_route_parent(
                state_dir, 'bridge.cycle', snapshot.owner_id,
                cycle_id=cycle_id, required_phase_heads=phase_heads,
            ):
                return True, None
        else:
            closed = intent_journal.read_route_parent_state(state_dir, 'bridge.cycle')
            if closed is None or closed.owner_id != snapshot.owner_id or closed.route_status != 'closed':
                return True, None
        return True, str(main_sha)
    except (intent_journal.JournalUnavailableError, phase_checkpoint.CheckpointError, OSError, ValueError, UnicodeError):
        print('bridge: integration checkpoint reconciliation held: required evidence unavailable or invalid')
        return True, None


def _unresolved_nonlegacy_push_pending(state_dir: 'Path') -> bool:
    """Return True when startup must settle or hold before any repo-side effects."""
    from nanobot.runtime import intent_journal, phase_checkpoint

    ledger_dir = Path(state_dir) / 'ledger'
    if Path(state_dir).is_symlink():
        return True
    if not ledger_dir.exists():
        return False
    ledger_path = ledger_dir / 'cycles.jsonl'
    try:
        if ledger_dir.is_symlink() or ledger_path.is_symlink() or not ledger_path.is_file():
            return True
        with ledger_path.open('rb') as ledger_file:
            raw = ledger_file.read(_MAX_ACTIVE_CYCLE_LEDGER_BYTES + 1)
        rows = _parse_strict_cycle_ledger(raw)
    except (OSError, ValueError, UnicodeError):
        return True
    pending: dict[str, list[tuple[int, dict]]] = {}
    resolved: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.get('phase') != 'outcome':
            continue
        cycle_id = str(row.get('cycle_id') or '').strip()
        if not cycle_id:
            continue
        if row.get('outcome') == 'push_pending':
            pending.setdefault(cycle_id, []).append((index, row))
        elif row.get('outcome') in _LATE_PUSH_RESOLUTIONS or (
            row.get('outcome') == 'partial' and row.get('reason') == 'service_only'
        ):
            resolved.setdefault(cycle_id, []).append(index)
    try:
        snapshot = intent_journal.read_route_parent_state(state_dir, 'bridge.cycle')
        checkpoint = (
            phase_checkpoint.load_checkpoint(state_dir, owner_id=snapshot.owner_id)
            if snapshot is not None else None
        )
    except (intent_journal.JournalUnavailableError, phase_checkpoint.CheckpointError, OSError, ValueError):
        return True
    for cycle_id, pending_rows in pending.items():
        resolutions = resolved.get(cycle_id, [])
        if len(pending_rows) != 1:
            return True
        pending_index, row = pending_rows[0]
        if resolutions:
            if len(resolutions) != 1 or resolutions[0] < pending_index:
                return True
            continue
        mode = row.get('checkpoint_mode')
        owner_id = row.get('checkpoint_owner_id')
        if mode not in {'legacy', 'checkpointed'}:
            return True
        if mode == 'legacy':
            if snapshot is not None and (
                snapshot.parent_started or snapshot.phase_receipts or snapshot.has_attempt_evidence
            ):
                return True
            continue
        if mode == 'checkpointed' and (
            snapshot is None or snapshot.route_status != 'active' or not snapshot.parent_started
            or owner_id != snapshot.owner_id or checkpoint is None
            or checkpoint.status not in {'running', 'complete'}
            or checkpoint.cycle_id != cycle_id or checkpoint.phase != 'integration'
            or (checkpoint.branch, checkpoint.base_sha) != (
                row.get('branch'), str(row.get('main_sha_before') or '').lower(),
            )
        ):
            return True
        return True
    return False


def _delivery_from_changed_files(files_changed: object) -> tuple[bool, str]:
    """Resolve delivery conservatively; an empty/unknown path list is unknown."""
    if not isinstance(files_changed, list) or not files_changed:
        return False, "unknown"
    from nanobot.runtime.service_paths import is_service_only
    return not is_service_only(files_changed), "known"


def _mark_integrated_delivery(result: dict) -> None:
    """Recompute provisional candidate delivery after integration succeeds."""
    from nanobot.runtime.service_paths import is_delivered
    result['delivered'] = is_delivered(True, result.get('files_changed'))


def _finish_pending_pushes(repo_root: 'Path', state_dir: 'Path') -> int:
    """#1709 increment 2: at the same safe cycle-start boundary as
    :func:`_pickup_staged_promotions` (bridge lock held, HEAD on clean
    ``main``), resolve every terminal ``outcome: push_pending`` cycle whose
    push a prior cycle's exhausted transient-connection retries left undone.

    For each ``push_pending`` row without a LATER same-``cycle_id`` row in
    :data:`_LATE_PUSH_RESOLUTIONS` (idempotency: a resolved row is skipped
    on every later call):

    - The branch no longer exists -> ``abandoned``. Nothing left to push.
    - ``origin/main`` has moved past the row's recorded ``main_sha_before``
      -> ``superseded``. Never merge or rebase onto a moved base
      automatically (a non-fast-forward is a decision, not a retry) — the
      branch is KEPT for forensics, the same policy every other
      unintegrated cycle branch in this module already gets (only a
      confirmed successful integration ever deletes one).
    - ``origin/main`` is unchanged -> redo exactly what
      :func:`_integrate_cycle_to_main` would have done (checkout main at
      the current tip, ``--no-ff`` merge the branch, push) and record
      ``pushed_late`` with the ORIGINAL ``cycle_id`` on success, then
      delete the branch (:func:`_cleanup_cycle_branch`), same as a normal
      integration. A further push failure here writes NO new row — the
      cycle is left ``push_pending`` for the next cycle-start to retry.

    Returns the number of rows resolved this call. Fail-open: any
    unexpected error is printed and 0 is returned so a bookkeeping bug here
    can never block the normal cycle.
    """
    import subprocess as _sp_late

    try:
        from nanobot.runtime.cycle_ledger import record_cycle_outcome
    except Exception as _e:
        print(f'bridge: late-push pickup: import failed ({_e}); skipping')
        return 0
    try:
        ledger_dir = Path(state_dir) / 'ledger'
        ledger_path = ledger_dir / 'cycles.jsonl'
        if not ledger_dir.exists():
            return 0
        if ledger_dir.is_symlink() or ledger_path.is_symlink() or not ledger_path.is_file():
            print('bridge: late-push pickup held: active cycle ledger unavailable')
            return 0
        try:
            with ledger_path.open('rb') as ledger_file:
                raw_ledger = ledger_file.read(_MAX_ACTIVE_CYCLE_LEDGER_BYTES + 1)
        except OSError:
            print('bridge: late-push pickup held: active cycle ledger unavailable')
            return 0
        if len(raw_ledger) > _MAX_ACTIVE_CYCLE_LEDGER_BYTES:
            print('bridge: late-push pickup held: active cycle ledger exceeds size limit')
            return 0
        if raw_ledger and not raw_ledger.endswith(b'\n'):
            print('bridge: late-push pickup held: active cycle ledger has incomplete tail')
            return 0

        rows = _parse_strict_cycle_ledger(raw_ledger)
        pending_by_cycle: dict[str, dict] = {}
        resolved_cycles: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or row.get('phase') != 'outcome':
                continue
            cid = str(row.get('cycle_id') or '').strip()
            if not cid:
                continue
            outcome = str(row.get('outcome') or '')
            if outcome == 'push_pending':
                pending_by_cycle[cid] = row
            elif outcome in _LATE_PUSH_RESOLUTIONS or (
                outcome == 'partial' and row.get('reason') == 'service_only'
            ):
                # A service-only late push is recorded as the ordinary
                # Rule-C partial outcome; it still resolves its pending push.
                resolved_cycles.add(cid)
        todo = {cid: row for cid, row in pending_by_cycle.items() if cid not in resolved_cycles}
        if not todo:
            return 0

        git = _git_cmd(repo_root)
        resolved_count = 0
        for cycle_id, row in todo.items():
            branch = str(row.get('branch') or '')
            main_sha_before = str(row.get('main_sha_before') or '')
            files_changed = row.get('files_changed')
            if not isinstance(files_changed, list) or not files_changed:
                # Older push_pending rows normalized missing path evidence to
                # []. Recover the candidate diff while its branch still exists;
                # otherwise successful recovery would delete the only source of
                # delivery truth and leave the demand permanently unknown.
                if branch:
                    recovered = _sp_late.run(
                        git + ['diff', '--name-only', f'{main_sha_before}...{branch}'],
                        capture_output=True, text=True,
                    )
                    if recovered.returncode == 0:
                        files_changed = [
                            path for path in recovered.stdout.splitlines() if path.strip()
                        ]
                    else:
                        files_changed = []
                else:
                    files_changed = []
            delivered, delivery_state = _delivery_from_changed_files(files_changed)
            if not branch:
                # A push_pending row with no branch name is not something this
                # boundary can act on either way — skip rather than guess.
                continue

            checkpoint_match, reconciled_sha = _reconcile_pending_integration_checkpoint(
                repo_root, state_dir, cycle_id=cycle_id, branch=branch,
                base_sha=main_sha_before, ledger_rows=rows,
            )
            if checkpoint_match:
                if reconciled_sha is None:
                    # Never fall through to legacy merge/push or abandonment
                    # while matching integration evidence remains uncertain.
                    continue
                main_sha_after = reconciled_sha
                if delivered:
                    late_outcome, late_reason = 'pushed_late', None
                elif delivery_state == 'known':
                    late_outcome, late_reason = 'partial', 'service_only'
                else:
                    late_outcome, late_reason = 'pushed_late', 'delivery_unknown'
                _v, _vr = _derive_cycle_verdict(late_outcome, late_reason)
                if delivery_state == 'unknown':
                    _v, _vr = 'inconclusive', 'delivery_unknown'
                record_cycle_outcome(
                    state_dir, cycle_id, late_outcome, late_reason, files_changed, branch,
                    verdict=_v, verdict_reason=_vr, delivered=delivered,
                    delivery_state=delivery_state,
                )
                try:
                    from nanobot.runtime import open_increment as _open_increment_reconciled
                    _pending_cleared = _open_increment_reconciled.clear_pending_on_integration(
                        state_dir, cycle_id,
                    )
                except Exception:
                    _pending_cleared = False
                if _pending_cleared:
                    _cleanup_cycle_branch(repo_root, branch)
                else:
                    print(f'bridge: reconciled late push: pending-clear save failed for {branch}; branch kept')
                print(
                    f'bridge: reconciled late push: {branch} (cycle {cycle_id}) '
                    f'verified at {main_sha_after}; no merge/push repeated'
                )
                resolved_count += 1
                continue

            branch_ref = _sp_late.run(
                git + ['show-ref', '--verify', '--quiet', f'refs/heads/{branch}'],
                capture_output=True,
            )
            if branch_ref.returncode != 0:
                _v, _vr = _derive_cycle_verdict('abandoned', 'push_pending_branch_missing')
                record_cycle_outcome(
                    state_dir, cycle_id, 'abandoned', 'push_pending_branch_missing', files_changed, branch,
                    verdict=_v, verdict_reason=_vr, delivered=False,
                    delivery_state=delivery_state,
                )
                print(f'bridge: late push: {branch} (cycle {cycle_id}) no longer exists — recorded abandoned')
                resolved_count += 1
                continue

            _sp_late.run(git + ['fetch', 'origin', 'main'], capture_output=True, text=True)
            current_origin_main = _sp_late.run(
                git + ['rev-parse', 'origin/main'], capture_output=True, text=True,
            ).stdout.strip()
            if not current_origin_main:
                # Could not confirm origin/main's tip this cycle — try again
                # next cycle-start rather than guess (fail-open, no row written).
                continue

            if main_sha_before and current_origin_main != main_sha_before:
                _v, _vr = _derive_cycle_verdict('superseded', 'push_pending_main_moved')
                record_cycle_outcome(
                    state_dir, cycle_id, 'superseded', 'push_pending_main_moved', files_changed, branch,
                    verdict=_v, verdict_reason=_vr, delivered=False,
                    delivery_state=delivery_state,
                )
                print(
                    f"bridge: late push: origin/main moved past {branch}'s recorded base "
                    f'(cycle {cycle_id}) — recorded superseded; branch kept for forensics'
                )
                resolved_count += 1
                continue

            # origin/main is unchanged since the original attempt: redo the
            # merge against the current tip and push, exactly what
            # _integrate_cycle_to_main would have done at cycle end.
            co_main = _sp_late.run(
                git + ['checkout', '-B', 'main', current_origin_main], capture_output=True, text=True,
            )
            if co_main.returncode != 0:
                continue  # fail-open; retry at the next cycle-start
            merge = _sp_late.run(
                git + [
                    'merge', '--no-ff', branch,
                    '-m', f'merge: integrate {branch} (late push, cycle {cycle_id})',
                ],
                capture_output=True, text=True,
            )
            if merge.returncode != 0:
                _sp_late.run(git + ['merge', '--abort'], capture_output=True)
                _sp_late.run(git + ['reset', '--hard', current_origin_main], capture_output=True)
                continue  # fail-open; retry at the next cycle-start
            push = _sp_late.run(
                git + ['push', f'--force-with-lease=main:{current_origin_main}', 'origin', 'main'],
                capture_output=True, text=True,
            )
            if push.returncode != 0:
                _sp_late.run(git + ['reset', '--hard', current_origin_main], capture_output=True)
                continue  # still can't push — leave push_pending, retry next cycle-start

            main_sha_after = _sp_late.run(
                git + ['rev-parse', 'HEAD'], capture_output=True, text=True,
            ).stdout.strip()
            # A late-pushed service-only change integrated into Git but did
            # not deliver work. Preserve the ordinary Rule-C non-delivery
            # outcome/verdict so futility and recent-failure readers agree.
            if delivered:
                late_outcome, late_reason = 'pushed_late', None
            elif delivery_state == 'known':
                late_outcome, late_reason = 'partial', 'service_only'
            else:
                # Historical rows with no paths are not enough evidence to
                # classify the branch as service-only or delivered.
                late_outcome, late_reason = 'pushed_late', 'delivery_unknown'
            _v, _vr = _derive_cycle_verdict(late_outcome, late_reason)
            if delivery_state == 'unknown':
                _v, _vr = 'inconclusive', 'delivery_unknown'
            record_cycle_outcome(
                state_dir, cycle_id, late_outcome, late_reason, files_changed, branch,
                verdict=_v, verdict_reason=_vr, delivered=delivered,
                delivery_state=delivery_state,
            )
            # N3 (round 2/3 external re-check, architect resolution
            # 2026-09-26): a late push is a genuine integration success --
            # a pending open increment for THIS cycle_id is resolved by it,
            # exactly like the immediate integration path
            # (_integrate_cycle_to_main) already clears. Without this, a
            # kept increment that finishes here still reads as pending
            # forever; the next `keep` then fails with resume_branch_missing
            # even though the work already integrated. The branch is
            # deleted only if the clear itself was saved (or nothing was
            # pending for this cycle) -- a failed save must not delete a
            # branch a retry would still need.
            try:
                from nanobot.runtime import open_increment as _open_increment_late_push

                _pending_cleared = _open_increment_late_push.clear_pending_on_integration(state_dir, cycle_id)
            except Exception:
                _pending_cleared = False
            if _pending_cleared:
                _cleanup_cycle_branch(repo_root, branch)
            else:
                print(f'bridge: late push: pending-clear save failed for {branch}; branch kept for a retry')
            print(f'bridge: late push: {branch} (cycle {cycle_id}) pushed to main at {main_sha_after}')
            resolved_count += 1
        return resolved_count
    except Exception as _exc:
        print(f'bridge: late-push pickup failed: {_exc!r}')
        return 0


_FORENSIC_CYCLE_BRANCH_KEEP = 20


_EVO_NODE_REF_KEEP = 20


def _prune_stale_cycle_branches(
    repo_root: 'Path', keep: int = _FORENSIC_CYCLE_BRANCH_KEEP, state_dir: 'Path | None' = None,
) -> dict:
    """Bound the number of leaked ``selfevo/cycle-*`` branches (#830).

    Every cycle runs on its own ``selfevo/cycle-<id>`` branch. Integrated
    branches are removed by ``_cleanup_cycle_branch``; forensic ones
    (gate-failed, blocked-file, repair-exhausted, empty-integration) are
    intentionally kept for inspection but were never bounded, so they grew
    one-per-failed-cycle without limit (162 accumulated on the eeepc host).
    The full per-cycle record already lives in ``state/ledger/cycles.jsonl`` —
    a branch older than the retention window adds nothing the ledger lacks.

    Deletes: (a) every cycle branch already merged into ``origin/main`` (its
    commits are safely in main), and (b) all but the newest ``keep`` unmerged
    (forensic) cycle branches by commit date. Never deletes the branch that is
    currently checked out, nor one whose tip sha is still indexed by the
    #877 evolution tree (``evolution_tree.tree_indexed_shas`` — fail-open to
    an empty set, so this exemption is a no-op wherever the tree is absent
    or empty). Also prunes the ``evo/node-*`` keeper refs #877 line-switches
    create, capped at :data:`_EVO_NODE_REF_KEEP` (see
    :func:`_prune_evo_node_refs`). Best-effort: never raises; a failed
    delete is not a cycle failure.

    Returns ``{"deleted": int, "kept": int}``.
    """
    import subprocess as _sp_prune

    if not repo_root.is_dir():
        return {'deleted': 0, 'kept': 0}
    git = _git_cmd(repo_root)

    def _run(args):
        return _sp_prune.run(git + args, capture_output=True, text=True)

    _sd = state_dir if state_dir is not None else STATE_DIR
    try:
        from nanobot.runtime.evolution_tree import tree_indexed_shas as _tree_indexed_shas
        _indexed_shas = _tree_indexed_shas(_sd)
    except Exception:
        _indexed_shas = set()

    # ADR-035 keep-work (#1942 B2): never prune the branch a PENDING open
    # increment still points at -- its checkpoint commits are the whole
    # point of a future `keep` decision. Every killed cycle now leaves an
    # unmerged forensic branch (checkpointing means there is always at
    # least one commit), so this exemption is load-bearing, not
    # belt-and-suspenders: without it, a busy supply-hold backoff could
    # outlive the `keep` forensic-branch window and silently lose the work.
    try:
        from nanobot.runtime.open_increment import pending_open_increment as _pending_oi_branch
        _pending_branch = (_pending_oi_branch(_sd) or {}).get('branch') or ''
    except Exception:
        _pending_branch = ''

    try:
        current = _run(['rev-parse', '--abbrev-ref', 'HEAD']).stdout.strip()

        merged_out = _run(
            ['branch', '--merged', 'origin/main', '--list', 'selfevo/cycle-*']
        ).stdout
        merged = {
            ln.strip().lstrip('*+ ').strip()  # '*' current, '+' checked-out in a worktree
            for ln in merged_out.splitlines()
            if ln.strip()
        }

        listed = _run(
            ['for-each-ref', '--sort=-committerdate',
             '--format=%(refname:short)', 'refs/heads/selfevo/cycle-*']
        ).stdout
        all_branches = [ln.strip() for ln in listed.splitlines() if ln.strip()]
        unmerged = [b for b in all_branches if b not in merged]

        to_delete = set(merged)
        to_delete.update(unmerged[keep:])
        to_delete.discard(current)  # never delete the branch we are on
        to_delete.discard('')
        to_delete.discard(_pending_branch)  # ADR-035 keep-work: see above

        # #877: never delete a branch whose tip sha the evolution tree still
        # indexes (e.g. a forensic branch that also happens to be a
        # recorded node's source — belt-and-suspenders alongside the
        # evo/node-* keeper refs, which live under a different prefix and
        # are never matched by the selfevo/cycle-* glob above anyway).
        if _indexed_shas and to_delete:
            _survivors = {
                b for b in to_delete
                if _run(['rev-parse', b]).stdout.strip() in _indexed_shas
            }
            to_delete -= _survivors

        deleted = 0
        for branch in to_delete:
            if _run(['branch', '-D', branch]).returncode == 0:
                deleted += 1

        deleted += _prune_evo_node_refs(repo_root, current, _sd)

        return {'deleted': deleted, 'kept': max(len(all_branches) - deleted, 0)}
    except Exception:
        return {'deleted': 0, 'kept': 0}


def _prune_evo_node_refs(repo_root: 'Path', current_branch: str, state_dir: 'Path | None' = None) -> int:
    """Bound the ``evo/node-*`` keeper refs a #877 line switch creates.

    Keeps the newest :data:`_EVO_NODE_REF_KEEP` refs by commit date,
    deleting older ones. Never deletes the currently checked-out branch,
    nor one whose tip sha equals the evolution tree's live
    ``current_sha`` (the current line's own keeper, if any happens to
    exist). Fail-open: any error returns 0 (nothing deleted), never raises.
    """
    import subprocess as _sp_evo

    if not repo_root.is_dir():
        return 0
    git = _git_cmd(repo_root)

    def _run(args):
        return _sp_evo.run(git + args, capture_output=True, text=True)

    try:
        _sd = state_dir if state_dir is not None else STATE_DIR
        try:
            from nanobot.runtime.evolution_tree import current_sha as _tree_current_sha
            _live_sha = _tree_current_sha(_sd) or ''
        except Exception:
            _live_sha = ''

        listed = _run(
            ['for-each-ref', '--sort=-committerdate',
             '--format=%(refname:short) %(objectname)', 'refs/heads/evo/node-*']
        ).stdout
        entries = []
        for ln in listed.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            parts = ln.split(' ', 1)
            if len(parts) == 2:
                entries.append((parts[0], parts[1]))

        stale = entries[_EVO_NODE_REF_KEEP:]
        deleted = 0
        for name, sha in stale:
            if name == current_branch or sha == _live_sha:
                continue
            if _run(['branch', '-D', name]).returncode == 0:
                deleted += 1
        return deleted
    except Exception:
        return 0


#: #1381: files the bridge's own ungated bookkeeping commits may touch on
#: ``main`` (structured errors/lessons, MEMORY.md bookkeeping, the memory
#: archiver's outputs). Local-only commits confined to these paths are the
#: bridge's, and :func:`_catch_up_main` may carry them over ``origin/main``;
#: anything else on local ``main`` is left exactly where it is.
_BOOKKEEPING_FILES = frozenset({
    'lessons/errors.yaml', 'lessons/lessons.yaml',
    'memory/MEMORY.md', 'memory/MEMORY_ARCHIVE.md', 'memory/HISTORY.md',
})
_BOOKKEEPING_PREFIXES = ('lessons/archive/',)
#: Where local-only commits the bridge will not carry over are parked before
#: anything can destroy them (the integration path's ``checkout -B main
#: <base>`` force-resets local ``main``). Nothing is lost silently; the ref
#: is named on the ledger row and an operator decides.
_STRANDED_MAIN_REF = 'refs/bridge/stranded-main'
_GIT_SYNC_TIMEOUT = 60


def _is_bookkeeping_path(path: str) -> bool:
    return path in _BOOKKEEPING_FILES or path.startswith(_BOOKKEEPING_PREFIXES)


def _catch_up_main(repo_root: 'Path', state_dir: 'Path | None' = None, cycle_id: str = '') -> dict:
    """#1381: bring the resting local ``main`` up to ``origin/main``.

    Cycles branch off ``origin/main`` (:func:`_setup_cycle_branch`), but the
    checkout RESTS on local ``main``, and that is the branch ``git clean -fd``
    runs on, the curator writes into, and every between-cycle reader sees.
    Nothing used to move local ``main`` forward; once upstream landed anything
    the F6 guard (with its old two-point diff) refused every bookkeeping push,
    local ``main`` accumulated unpushed commits and fell behind for good — the
    ``.gitignore`` rule protecting ``lessons/index.md`` sat on ``origin/main``
    and on every cycle branch while the clean that deletes the index ran on a
    ``main`` without it (#1354).

    Decision table, using the ``origin/main`` ref the cycle already fetched;
    "bookkeeping" means every local-only file (``origin/main...main``) is in
    :data:`_BOOKKEEPING_FILES` / :data:`_BOOKKEEPING_PREFIXES` — the paths the
    bridge itself writes on ``main`` through the four ungated paths:

    * in sync → ``noop`` (no row).
    * behind, not ahead → ``ff`` (``merge --ff-only``; nothing rewritten).
    * ahead, bookkeeping only → ``rebase`` onto ``origin/main`` when behind,
      then ``push origin main`` (``pushed`` true/false). When not behind, just
      ``push``. This is what the refused push would have done.
    * ahead with a non-bookkeeping file, or a rebase conflict → ``left`` /
      ``rebase_conflict``: ``main`` is not rewritten, and its tip is parked
      under :data:`_STRANDED_MAIN_REF` so the integration path's later
      ``checkout -B main <base>`` cannot silently destroy it. The row names
      the ref; an operator decides.
    * ``origin/main`` unreadable → ``unavailable`` (nothing done, said so).

    Every non-``noop`` outcome is a ``workspace_sync`` ledger row (``action``,
    ``behind``, ``ahead``, ``local_files`` + ``local_files_total``,
    ``pushed``, ``detail``, ``cycle_id``) and a ``bridge-sync:`` journal line.
    A persisting ``left`` is one row per cycle: a stranded ``main`` is the
    incident and the row is how it is seen. Fail-open: any error → ``error``;
    after a failed rebase the helper aborts and re-asserts ``HEAD`` on
    ``main`` so the shared checkout is never left mid-rebase.
    """
    import subprocess as _sp_sync
    git = _git_cmd(repo_root)
    row: dict = {'phase': 'workspace_sync', 'action': 'noop', 'behind': None, 'ahead': None}
    if cycle_id:
        row['cycle_id'] = cycle_id

    def _run(*args: str):
        return _sp_sync.run(git + list(args), capture_output=True, text=True, timeout=_GIT_SYNC_TIMEOUT)

    def _count(rng: str) -> 'int | None':
        out = _run('rev-list', '--count', rng)
        return int(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip().isdigit() else None

    def _park(tag: str) -> None:
        parked = _run('update-ref', _STRANDED_MAIN_REF, 'main')
        row['stranded_ref'] = _STRANDED_MAIN_REF if parked.returncode == 0 else None
        row['action'] = tag

    def _push() -> None:
        push = _run('push', 'origin', 'main')
        row['pushed'] = push.returncode == 0
        if push.returncode != 0:
            row['detail'] = (push.stderr or push.stdout or '').strip()[-200:]

    try:
        behind, ahead = _count('main..origin/main'), _count('origin/main..main')
        row.update(behind=behind, ahead=ahead)
        if behind is None or ahead is None:
            row['action'] = 'unavailable'
        elif behind == 0 and ahead == 0:
            return row
        elif ahead == 0:
            ff = _run('merge', '--ff-only', 'origin/main')
            row['action'] = 'ff' if ff.returncode == 0 else 'ff_failed'
            if ff.returncode != 0:
                row['detail'] = (ff.stderr or ff.stdout or '').strip()[-200:]
        else:
            diff = _run('diff', '--name-only', 'origin/main...main')
            local_files = [f.strip() for f in diff.stdout.splitlines() if f.strip()]
            row['local_files'], row['local_files_total'] = local_files[:20], len(local_files)
            if diff.returncode != 0 or not local_files or not all(_is_bookkeeping_path(f) for f in local_files):
                _park('left')
            elif behind == 0:
                row['action'] = 'push'
                _push()
            else:
                rebase = _run('rebase', 'origin/main')
                if rebase.returncode != 0:
                    _run('rebase', '--abort')
                    head = _run('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
                    if head != 'main':
                        _run('rebase', '--quit')
                        _run('checkout', '-f', 'main')
                    _park('rebase_conflict')
                    row['detail'] = (rebase.stderr or rebase.stdout or '').strip()[-200:]
                else:
                    row['action'] = 'rebase'
                    after = _run('diff', '--name-only', 'origin/main...main')
                    after_files = [f.strip() for f in after.stdout.splitlines() if f.strip()]
                    if not after_files:
                        row['pushed'] = 'nothing_to_push'  # every commit was already upstream
                    elif all(_is_bookkeeping_path(f) for f in after_files):
                        _push()
                    else:
                        row['pushed'] = False
                        _park('rebase_left')
    except Exception as exc:
        row['action'] = 'error'
        row['detail'] = f'{type(exc).__name__}: {exc}'[:200]
    try:
        print(f"bridge-sync: local main {row['action']} (behind={row['behind']} ahead={row['ahead']})")
        if state_dir is not None:
            append_event(Path(state_dir), row)
    except Exception:
        pass
    return row


def _system_prompt_budget_fields(prompt_fit: Any) -> dict[str, Any]:
    """ozand/eeebot-ops-dashboard#368: the builder's resolved budgets
    (``last_fit["budget"]``: release pool, OPERATING.md reserve, AGENTS.md
    cap, total prompt budget, compaction window/reserve/threshold/keep) as
    top-level ``phase: system_prompt`` row fields. Numbers only; ``{}`` when
    the builder recorded none (older fakes), never fabricated defaults."""
    budget = prompt_fit.get('budget') if isinstance(prompt_fit, dict) else None
    return dict(budget) if isinstance(budget, dict) else {}


def _restore_to_main(repo_root: 'Path', state_dir: 'Path | None' = None, cycle_id: str = '') -> bool | str:
    """Restore the shared checkout to ``main`` and verify a clean tree.

    This is used after a cycle that does not integrate. It resets and cleans
    untracked, non-ignored files, catches up ``main``, then verifies both the
    branch and porcelain status. Ignored files remain by design. Returns
    ``True`` only for a clean ``main`` checkout; otherwise returns the exact
    porcelain lines that prevented a clean restore (or ``False`` for an
    earlier git failure). Callers must use ``is not True``.
    """
    import subprocess as _sp_restore
    if not repo_root.is_dir():
        return False
    git = _git_cmd(repo_root)
    try:
        _sp_restore.run(git + ['reset', '--hard'], capture_output=True)
        # First clean on the cycle branch (its .gitignore is origin/main's),
        # so stray untracked files cannot block the checkout below.
        _sp_restore.run(git + ['clean', '-fd'], capture_output=True)
        result = _sp_restore.run(git + ['checkout', 'main'], capture_output=True, text=True)
        if result.returncode != 0:
            result = _sp_restore.run(git + ['checkout', '-B', 'main', 'origin/main'], capture_output=True, text=True)
        if result.returncode == 0:
            _catch_up_main(repo_root, state_dir, cycle_id)
        # Second clean on the caught-up main: the rules the clean applies are
        # now upstream's, so a protected generated file survives.
        _sp_restore.run(git + ['clean', '-fd'], capture_output=True)
        # #1354: the curator's daily ExecStartPost is not enough for an index
        # that readers need during the day. Rebuild the deterministic catalogue
        # after every reset, while the checkout is on the authoritative main.
        # The instance repo's root .gitignore protects this generated file from
        # the clean above and from the status check below; no lesson body is
        # written by this call.
        # #1662: regenerate only when the checkout actually protects the file.
        # Without the ignore rule the index written here is the ``??`` entry
        # the status check below refuses, and every later cycle is blocked by
        # the bridge's own bookkeeping — the error card now genuinely lands on
        # origin/main, so ``lessons/`` exists on main wherever a card shipped.
        try:
            _idx_ignored = _sp_restore.run(
                git + ['check-ignore', '-q', 'lessons/index.md'], capture_output=True,
            ).returncode == 0
            if _idx_ignored:
                from nanobot.runtime.lesson_index import generate_index
                generate_index(repo_root)
        except Exception:
            pass
        head = _sp_restore.run(git + ['rev-parse', '--abbrev-ref', 'HEAD'], capture_output=True, text=True)
        
        if not (result.returncode == 0 and head.stdout.strip() == 'main'):
            return False
        status = _sp_restore.run(git + ['status', '--porcelain'], capture_output=True, text=True)
        if status.stdout.strip():
            dirty = status.stdout.strip()
            print(f'WARNING: restore left dirty tree for {repo_root}: {dirty}')
            return dirty
        return True
    except Exception:
        return False


def _auto_commit_uncommitted_work(
    repo_root: 'Path',
    branch: str,
    backlog_title: str = '',
    task_snippet: str = '',
) -> dict:
    """Safety net (#666): commit uncommitted subagent work before the smoke gate runs.

    Live-observed gap (#656 verification, 2026-07-06): a subagent implemented real
    changes via edit_file but finished its turn without running ``git commit``. The
    bridge saw ``cycle_commit_count == 0``, skipped the gate entirely, and the
    ``finally``-block :func:`_restore_to_main` discarded the uncommitted work — every
    following cycle re-did (and re-lost) the same task.

    Only meaningful when the caller has already established ``cycle_commit_count == 0``
    for this cycle. Checks ``git status --porcelain`` itself, so it is a no-op (and
    returns ``committed: False``) on a clean tree.

    Files matching ``_BLOCKED_FILE_PATTERNS`` (secret-shaped names, lockfiles, ``.git``
    internals, ...) are excluded from the auto-commit and reported back — the smoke
    gate remains the actual arbiter of whether the *included* changes are good; this
    function only decides whether the subagent's uncommitted work gets a chance to be
    judged by that gate at all.

    Rule for a subagent that died on its LLM call (#1281, decided 2026-09-05):
    its uncommitted edits are ELIGIBLE. The caller runs this unconditionally
    before it classifies the cycle, so a transport failure after ``edit_file``
    reaches the gate exactly like a forgotten ``git commit``; only when nothing
    was committed does the cycle become ``executor_llm_error`` (#1280). Kept,
    not gated, because the measured firings (2 of 92 dead-executor cycles up
    to 2026-09-04, 0 of 6 after #1282; both integrations were coherent
    single-purpose diffs with their self-tests updated, never reverted, and
    each was extended by later cycles) show the net committing finished work
    whose author died before its own ``git commit``, not half-applied edits.
    The gate stays the arbiter. Every such firing is countable: the outcome
    row carries ``executor_llm_error: true`` beside ``outcome: success``, and
    the result's learnings carry the provider error. Rejected: gating on
    per-file smoke coverage (discards gate-green work to defend against a
    case not observed in 92) and skipping the commit with ``no_commit``
    (re-loses the work the net exists to keep, then re-offers the request
    up to three times to redo it).

    Returns ``{"committed": bool, "excluded": list[str], "files_committed": int}``.
    Never raises — degrades to ``committed: False`` on any git failure.
    """
    import re as _re_auto
    import subprocess as _sp_auto

    git = _git_cmd(repo_root)
    try:
        status = _sp_auto.run(git + ['status', '--porcelain', '-uall'], capture_output=True, text=True)
    except Exception:
        return {'committed': False, 'excluded': [], 'files_committed': 0}
    if status.returncode != 0 or not status.stdout.strip():
        return {'committed': False, 'excluded': [], 'files_committed': 0}

    changed_files: list[str] = []
    for line in status.stdout.splitlines():
        if not line.strip():
            continue
        # Porcelain format: "XY <path>" (or "XY <old> -> <new>" for renames).
        path = line[3:].strip()
        if ' -> ' in path:
            path = path.split(' -> ', 1)[1]
        path = path.strip('"')
        if path:
            changed_files.append(path)

    # NOTE: intentionally a for-loop, not a comprehension assigned in one shot —
    # tests/test_mutation_surfaces.py AST-extracts any module-level assignment
    # whose source mentions _BLOCKED_FILE_PATTERNS as a "constant" to splice into
    # its isolated exec() of _validate_mutation_surfaces(); a one-line comprehension
    # here would get swept up by that (fragile, but out of scope to fix in #666).
    excluded_set: set[str] = set()
    for f in changed_files:
        if _is_blocked_filename(f):
            excluded_set.add(f)
    excluded = sorted(excluded_set)
    included = [f for f in changed_files if f not in excluded_set]

    if not included:
        return {'committed': False, 'excluded': excluded, 'files_committed': 0}

    for f in included:
        try:
            _sp_auto.run(git + ['add', '--', f], capture_output=True, text=True)
        except Exception:
            pass

    title = (backlog_title or task_snippet or 'subagent task').strip()
    title = _re_auto.sub(r'\s+', ' ', title)[:120]
    if len(included) == 1:
        paths_desc = included[0]
    else:
        joined = ", ".join(included)
        paths_desc = joined if len(joined) <= 60 and len(included) <= 3 else f"{len(included)} paths"
    subject = f'selfevo: auto-commit residual state — {paths_desc}'
    body = (
        f'Subagent finished on {branch} without running git commit; the bridge\n'
        'committed its working-tree changes so the smoke gate can evaluate them (#666, #1906).\n\n'
        f'attempted: {title}\n'
        'outcome: incomplete\n\n'
        'Selfevo-Residual: true'
    )
    try:
        commit = _sp_auto.run(
            git + ['commit', '-m', subject, '-m', body],
            capture_output=True, text=True,
        )
    except Exception:
        return {'committed': False, 'excluded': excluded, 'files_committed': 0}
    if commit.returncode != 0:
        return {'committed': False, 'excluded': excluded, 'files_committed': 0}
    return {'committed': True, 'excluded': excluded, 'files_committed': len(included)}


# #955 — operator knob: default-off, fail-open prompt dump.
# Write exact system and task prompts to state/prompts/<cycle_id>.{system,task}.txt
# before each subagent spawn so operators can inspect what the bridge sent.
# NOT added to FITNESS_SIDECARS — this is diagnostic output, not a fitness input.
_SELFEVO_DUMP_PROMPTS_ENV = 'SELFEVO_DUMP_PROMPTS'
_DUMP_PROMPTS_RETENTION = 20  # max stored cycle prompt pairs (system + task)


def dump_spawn_prompts(
    state_dir: 'Path',
    cycle_id: str,
    system_prompt: str,
    task_prompt: str,
) -> None:
    """Write system and task prompts to state/prompts/<cycle_id>.{system,task}.txt.

    Gated by ``SELFEVO_DUMP_PROMPTS`` env var (default-off). Fail-open:
    any write or retention error is swallowed so a disk/permission issue
    can never block a spawn. Bounded retention: after writing, prunes the
    oldest ``.system.txt`` files (and matching ``.task.txt``) so at most
    :data:`_DUMP_PROMPTS_RETENTION` cycle pairs are kept.

    Not added to ``FITNESS_SIDECARS`` — this is diagnostic output only.
    """
    if os.environ.get(_SELFEVO_DUMP_PROMPTS_ENV, '0').strip().lower() not in {
        '1', 'true', 'yes', 'on',
    }:
        return
    try:
        prompts_dir = Path(state_dir) / 'prompts'
        prompts_dir.mkdir(parents=True, exist_ok=True)
        # Sanitize cycle_id for use as a filename component.
        import re as _re_dump
        safe_cycle = _re_dump.sub(r'[^A-Za-z0-9._-]', '-', str(cycle_id or 'unknown'))[:80]
        (prompts_dir / f'{safe_cycle}.system.txt').write_text(
            system_prompt, encoding='utf-8',
        )
        (prompts_dir / f'{safe_cycle}.task.txt').write_text(
            task_prompt, encoding='utf-8',
        )
        # Bounded retention: keep newest _DUMP_PROMPTS_RETENTION .system.txt files.
        existing = sorted(
            prompts_dir.glob('*.system.txt'),
            key=lambda p: p.stat().st_mtime,
        )
        excess = len(existing) - _DUMP_PROMPTS_RETENTION
        if excess > 0:
            for old in existing[:excess]:
                try:
                    old.unlink(missing_ok=True)
                    task_counterpart = old.with_suffix('').with_suffix('.task.txt')
                    task_counterpart.unlink(missing_ok=True)
                except Exception:
                    pass
    except Exception:
        pass  # fail-open: never block a spawn


#: #1843: paths a per-cycle BOOKKEEPING commit writes to, exclusively.
#: A commit whose entire changed-file list falls under one of these
#: prefixes carries no work-content — see
#: `_recent_commit_is_bookkeeping_only`. `diary/` is the only member
#: today (`_write_diary_open_entry`, ADR-028 rule 2, one commit every
#: cycle); a future per-cycle bookkeeping commit under a different path
#: is covered by adding its prefix here, not by a new special case.
_BOOKKEEPING_ONLY_PREFIXES: tuple[str, ...] = ('diary/',)


def _recent_commit_is_bookkeeping_only(paths: 'list[str]') -> bool:
    """True iff *paths* (a commit's full changed-file list) is non-empty
    and every path falls under :data:`_BOOKKEEPING_ONLY_PREFIXES`.

    Path-based, not subject-line text (#1843): the diary's fixed subject
    (``diary: cycle <id> opening entry (ADR-028)``) is reliable TODAY,
    written by exactly one function, but a later wording change would
    silently stop matching a subject-line filter while this one keeps
    working unchanged — the actual diff is what makes a commit
    bookkeeping, not what it says about itself. An EMPTY path list
    (an empty commit, or a merge git shows no diff for) is never
    bookkeeping by this check — no evidence either way, so it is kept
    visible rather than guessed away; the pre-existing `merge:`
    subject-line filter below already excludes merge commits on its own
    terms.
    """
    if not paths:
        return False
    return all(
        p.strip().replace('\\', '/').lstrip('/').startswith(_BOOKKEEPING_ONLY_PREFIXES)
        for p in paths if p.strip()
    )


def _recent_commits_with_paths(repo_root: 'Path', since: str) -> 'list[tuple[str, str, list[str]]] | None':
    """``(short_sha, subject, changed_paths)`` for every commit ``--since``
    *since*, newest first — the same window `_recent_git_log`
    (`nanobot.runtime.goal_text_utils`) reads, but with the changed-file
    list attached so `_recent_commit_is_bookkeeping_only` can classify
    each one (#1843). A standalone git call, not a change to
    `_recent_git_log` itself: that function's plain `--oneline` output
    is also read by the done-detection heuristics in
    `goal_text_utils.py`, which have no use for path data and must not
    pay for fetching it.

    ``\\x00`` (never a legal character in a git subject or path) separates
    commit records so a multi-line changed-file list can be split
    unambiguously. Best-effort — never raises; a git failure yields
    ``None`` (unknown), never ``[]`` -- a failed read and a genuinely
    empty commit window must not collapse into the same value for a
    caller like `_recent_activity_context`.
    """
    import subprocess as _sp

    from nanobot.runtime.commit_markers import (
        ARTIFICIAL_COMMIT_GREP_PATTERNS, is_artificial_commit_subject,
    )

    git_cmd = [
        'git', '-c', f'safe.directory={repo_root}', '-C', str(repo_root),
        'log',
        '--invert-grep', '-i',
        *(f'--grep={p}' for p in ARTIFICIAL_COMMIT_GREP_PATTERNS),
        '--pretty=format:%x00%h %s', '--name-only', f'--since={since}',
    ]
    try:
        raw = _sp.check_output(git_cmd, stderr=_sp.DEVNULL, timeout=10).decode(errors='replace')
    except Exception:
        return None
    commits: 'list[tuple[str, str, list[str]]]' = []
    for block in raw.split('\x00'):
        if not block.strip():
            continue
        block_lines = block.splitlines()
        header = block_lines[0]
        sha, _, subject = header.partition(' ')
        if not sha:
            continue
        if is_artificial_commit_subject(subject):
            continue
        paths = [ln for ln in block_lines[1:] if ln.strip()]
        commits.append((sha, subject, paths))
    return commits


def _recent_activity_context(
    state_dir: 'Path | None',
    selfevo_repo_root: 'Path | None',
    entries: 'list[tuple[Path, dict, float]] | None' = None,
) -> str:
    """Build a '## Recent activity (do not repeat)' block for the proposal prompt (#713).

    Novelty pressure: gives the subagent a quick, honest picture of what was
    just done or just rejected, so it does not re-propose/re-implement the
    same thing. Two sources:

    1. Recently completed — the last ~8 commit subject lines from
       `_recent_commits_with_paths` (the same #575 done-detection git-log
       window `_recent_git_log` reads, plus per-commit changed-file paths).
    2. Recently rejected/no-commit — a FAILURE PROXY, not a ledger: scans the
       same `state/subagents/results/*.json` directory `_get_previous_attempts`
       reads, for the ~5 most recent entries with a `rollback.reason` set or
       `result_status` in {'blocked', 'no_commit'}, WITHOUT filtering by title
       (unlike `_get_previous_attempts`, which is title-scoped). This is a
       best-effort recency signal derived from bridge result files, not a
       durable rejection ledger (see #704 for that).

    Fail-open: any missing dir/repo, or parse error, returns '' so the
    section is simply omitted from the prompt.
    """
    try:
        lines: list[str] = []

        # A repo path that does not exist at all is a config/setup gap, not
        # a git failure worth flagging as "unknown" -- stays silent, same
        # as before the small item below distinguished the two. Only a
        # git command failing against a repo that IS there gets "unknown".
        if selfevo_repo_root is not None and Path(selfevo_repo_root).is_dir():
            commits = _recent_commits_with_paths(selfevo_repo_root, since="7 days ago")
            # #1727: 4 of 8 subjects on the recorded prompts were
            # `merge: integrate selfevo/cycle-...` — the bridge's own
            # integration commits, not "recent work" a subagent should read
            # as novelty pressure. Skip any whose subject starts with `merge:`.
            #
            # #1843: a per-cycle BOOKKEEPING commit (today: the diary's
            # opening entry, ADR-028 rule 2 — written every cycle, unlike a
            # work commit written only on an accepted one) occupied half of
            # this 8-slot window on a live prompt and grows with the
            # rejection rate, shrinking the window exactly when the loop is
            # struggling and needs it most. Skipped by path
            # (`_recent_commit_is_bookkeeping_only`), not by this specific
            # subject text, so any future per-cycle bookkeeping commit is
            # covered by adding its path prefix, not a new special case.
            from nanobot.runtime.commit_markers import is_artificial_commit_subject

            if commits is None:
                # Small item (ADR-035 Test Contract, #1962): a git failure
                # is unknown, not "nothing recent" -- say so, rather than
                # silently omitting the section as if there were nothing to
                # report.
                lines.append('Recently completed (recent commits): unknown -- git read failed')
            else:
                subjects: list[str] = []
                for sha, subject, paths in commits:
                    subj_lower = subject.strip().lower()
                    if subj_lower.startswith('merge:') or is_artificial_commit_subject(subject):
                        continue
                    if _recent_commit_is_bookkeeping_only(paths):
                        continue
                    subjects.append(f'{sha} {subject}')
                    if len(subjects) >= 8:
                        break
                if subjects:
                    lines.append('Recently completed (recent commits):')
                    lines.extend(f'- {s}' for s in subjects)

        if state_dir is not None:
            results_dir = state_dir / 'subagents' / 'results'
            # #1040: use cached or single-pass result entries
            rejected: list[tuple[float, str]] = []
            for entry_path, data, mtime in _iter_result_entries(results_dir, entries=entries):
                reason = (data.get('rollback') or {}).get('reason')
                status = data.get('result_status')
                if not reason and status not in ('blocked', 'no_commit'):
                    continue
                # ADR-035 rule 1 (#1942): req/task come from the planning
                # session's own plan now, never a proposer-written request
                # -- result rows carry the plan's title only in
                # semantic_task_id, never backlog_title/task_title (both
                # sourced from a source_artifact/queue file that no longer
                # exists).
                title = (
                    data.get('backlog_title')
                    or data.get('task_title')
                    or data.get('semantic_task_id')
                    or data.get('cycle_id')
                    or '(untitled)'
                )
                note = reason or status or 'rejected'
                rejected.append((mtime, f'{title}: {note}'))
            rejected.sort(key=lambda x: x[0], reverse=True)
            top = [text for _, text in rejected[:5]]
            if top:
                if lines:
                    lines.append('')
                lines.append(
                    'Recently rejected / no-commit (proxy signal, not exhaustive):'
                )
                lines.extend(f'- {t}' for t in top)

        if not lines:
            return ''
        return '\n'.join(['## Recent activity (do not repeat)', *lines, ''])
    except Exception:
        return ''


def build_task(req: dict, goal_text: str, report_source: str,
               state_dir: 'Path | None' = None,
               repair_context: 'str | None' = None,
               selfevo_repo_root: 'Path | None' = None,
               max_iterations: int = 15,
               charter_in_system: bool = False,
               declared_tool_names: tuple[str, ...] | None = None) -> str:
    """Build a concrete task prompt for the subagent from the request payload.

    Args:
        goal_text: accepted for signature compatibility with every caller;
            no longer injected into the prompt (#1727 — the '## System
            mission' section now prints one line stating whether this task
            IS an operator priority, not the full priority-list text this
            param used to carry verbatim; three unrelated priorities'
            full descriptions were shown on every prompt regardless of what
            the executor was actually working on).
        repair_context: If set, adds a '## Repair context' section with the failed test
            traceback. Used by the closed-loop repair cycle (issue #526).
        selfevo_repo_root: If set (with state_dir), used to inject a
            '## Recent activity (do not repeat)' section (#713 novelty pressure).
        max_iterations: Resolved iteration cap for this subagent run (#578/#906).
            Interpolated into the prompt so the agent knows its actual budget.
        charter_in_system: When True the immutable operator charter is already
            present in the SubagentManager system_context (#944); the System
            mission section emits a single pointer line instead of the full
            charter text, eliminating the duplicate (~2.7 KB saved per spawn).
    """
    del goal_text  # #1727: kept as a parameter, no longer rendered — see above.
    task_title = req.get('task_title') or req.get('semantic_task_id') or 'subagent review task'
    request_id = req.get('request_id') or req.get('verification_task_id') or '?'
    cycle_id = req.get('cycle_id') or '?'
    source_artifact = req.get('source_artifact') or ''

    # #1727: read the source artifact only to parse its JSON — the raw text is
    # no longer echoed into the prompt (it repeated the title/instructions/
    # target already printed in Task:/Concrete task, four to five times per
    # message on the recorded prompts this issue measured).
    artifact_data: dict = {}
    if source_artifact and Path(source_artifact).exists():
        try:
            raw = Path(source_artifact).read_text(encoding='utf-8')
            artifact_data = json.loads(raw)
        except Exception:
            pass

    # Extract concrete task from backlog if coordinator injected it
    backlog_title = artifact_data.get('next_bounded_candidate', {}).get('title', '')
    backlog_instructions = artifact_data.get('next_bounded_candidate', {}).get('backlog_instructions', '')
    backlog_priority = artifact_data.get('next_bounded_candidate', {}).get('backlog_priority')
    # #1727: the only currently-populated "P<n>" signal on this artifact
    # shape — see the '## System mission' one-liner below. Both this and
    # backlog_priority are always unset by the sole live request writer
    # (llm_proposer.py's write_request), so today every rendered mission
    # line reads "not an operator priority" until a future issue threads a
    # real operator-priority number through demand-mode requests (#1708).
    curriculum_level = artifact_data.get('next_bounded_candidate', {}).get('curriculum_level')
    recommended_action = artifact_data.get('recommended_next_action', '')
    # #1118: the proposer's optional, FROZEN falsifiable claim (never rewritten
    # after write_request wrote it) — informational only, never enforced here.
    expected_outcome = artifact_data.get('expected_outcome') if isinstance(artifact_data.get('expected_outcome'), dict) else None

    # Build lessons context block from coordinator-injected cards
    lessons_context = req.get('lessons_context') or {}
    reflection_hints = lessons_context.get('reflection_hints') or []
    lessons_lines: list[str] = []
    if lessons_context.get('relevant_error'):
        err = lessons_context['relevant_error']
        lessons_lines += [
            '## Known pitfall for this task (from lessons/errors.yaml)',
            f"ID: {err.get('id')}  Title: {err.get('title')}",
            f"Root cause: {err.get('root_cause', '')}",
            f"Prevention: {err.get('prevention', '')}",
        ]
        # Add compact related hint if present (#1095); absent when empty → byte-identical.
        if err.get('related'):
            lessons_lines.append(f"Related: {err['related']}")
        lessons_lines.append('')
    if lessons_context.get('relevant_lesson'):
        less = lessons_context['relevant_lesson']
        less_id = less.get('id') or '<unknown>'
        lessons_lines += [
            '## Proven approach for this task (from lessons/lessons.yaml)',
            f"ID: {less_id}  Title: {less.get('title')}",
            f"Problem: {less.get('problem') or less.get('approach', '')}",
            f"Solution: {less.get('solution') or less.get('reusable_insight', '')}",
            f"If you apply this lesson, cite [Lesson {less_id}] in your proposal/response.",
        ]
        # Add compact related hint if present (#1095); absent when empty → byte-identical.
        if less.get('related'):
            lessons_lines.append(f"Related: {less['related']}")
        lessons_lines.append('')
    if reflection_hints:
        lessons_lines += [
            '## Recent reflections (how past cycles worked — steering hints)',
            # #1723(b): no [:200] re-slice here -- lessons_context already
            # bounds each hint at 320 chars, sentence-bounded (#1737).
            *[f'- {str(h)}' for h in reflection_hints[:3]],
            '',
        ]

    lines = [
        f'Task: {task_title}',
        f'Request ID: {request_id}',
        f'Cycle ID: {cycle_id}',
    ]
    # #1727: 'Goal ID' printed a constant (the single active goal id) in 20 of
    # 20 recorded prompts — no per-task signal, and no reader (ledger/
    # dashboard key on cycle_id/request_id). It cannot carry the real
    # per-task demand id without new plumbing (demand_id is kept out of the
    # request payload by design, and state/demand/rotation.json's served
    # map has no other per-task metadata to join against) — removed rather
    # than kept constant.
    if source_artifact:
        # #1727: one line for ledger tracing, replacing the fenced JSON dump
        # (see below) that repeated the title/instructions/target already in
        # Task:/Concrete task, four to five times per message.
        lines.append(f'Source artifact: {source_artifact}')
    # #913: report_source is optional now that goal_id no longer requires an
    # outbox bootstrap — an empty value (fresh install / registry-only state)
    # simply omits this cosmetic line instead of printing "Origin report: ".
    if report_source:
        lines.append(f'Origin report: {report_source}')
    # #1727: one line naming whether this task IS an operator priority,
    # replacing the full text of every OTHER operator priority the executor
    # is not working on this cycle (three unrelated priorities' full text,
    # described in more detail than the actual task, on every prompt).
    if curriculum_level:
        _mission_line = f'This task is operator priority P{curriculum_level}.'
    else:
        # ADR-035 rule 1 (#1942): the planning session chooses every task
        # now, including self-directed increments with no matched candidate
        # -- there is no proposer-authored assignment left to attribute this
        # line to.
        _mission_line = 'This task is not an operator priority; the planning session chose it.'
    # #954: charter is already in system_context when charter_in_system=True;
    # emit a single pointer line so the combined prompt has the charter text
    # exactly once.
    if charter_in_system:
        lines += [
            '',
            '## System mission (read before acting)',
            'Full operator charter: see system context (already loaded above).',
            _mission_line,
            '',
        ]
    else:
        lines += [
            '',
            '## System mission (read before acting)',
            _mission_line,
            '',
        ]
    _recent_activity = _recent_activity_context(state_dir, selfevo_repo_root)
    if _recent_activity:
        lines.append(_recent_activity)
    if lessons_lines:
        lines += lessons_lines

    # Inject doc-only budget notice if coordinator or demand item supplied one (#1090)
    doc_budget_notice = req.get('doc_budget_notice') or artifact_data.get('doc_budget_notice') or ''
    if doc_budget_notice:
        lines += [
            '## Value steering notice',
            str(doc_budget_notice),
            'Prefer code-bearing improvements (scripts/, runtime/, tests/) that create measurable runtime effects.',
            '',
        ]

    # #1727: current request's own target path (the same 'Target path: X'
    # marker _extract_target_path() reads elsewhere in this module — inlined
    # here, not called, so build_task's standalone-exec test contract
    # (tests/test_repair_loop.py) doesn't need a new stub for it).
    import re as _re_target
    _current_target_path = ''
    for _field in ('task', 'recommended_next_action'):
        _text = req.get(_field)
        if isinstance(_text, str) and _text:
            _m = _re_target.search(r'Target path:\s*(\S+)', _text)
            if _m:
                _current_target_path = _m.group(1).strip().rstrip(').,;')
                break

    # Inject previous attempts section so subagent knows what prior sessions did
    if state_dir is not None:
        _prev = _get_previous_attempts(
            state_dir=state_dir,
            semantic_task_id=str(req.get('semantic_task_id') or ''),
            target_path=_current_target_path,
        )
        if _prev:
            prev_lines = ['## Previous attempts for this task']
            for i, _p in enumerate(_prev, 1):
                _ts = str(_p.get('created_at', ''))[:16].replace('T', ' ')
                _c = _p.get('commits_pushed', 0) or 0
                _raw_kl = str((_p.get('key_learnings') or ['(no detail)'])[0])
                _kl = _raw_kl[:120]
                if len(_raw_kl) > 120:
                    _kl = _kl.rsplit(' ', 1)[0].rstrip() + '…'
                _status = _p.get('result_status', 'completed')
                if _c > 0:
                    _outcome_str = f'{_c} commit(s) pushed ✓'
                else:
                    _outcome_str = f'no commits ({_status})'
                prev_lines.append(f'- Attempt {i} ({_ts} UTC): {_outcome_str}. {_kl}')
            # #954: removed forced-commit fallback — if the task is already done
            # the executor reports outcome: "skipped" without a mandatory
            # bookkeeping commit (a commit whose only purpose is to mark work
            # done counts as an integration and corrupts the ledger).
            prev_lines.append('')
            lines += prev_lines

    # #1727: ONE '## Concrete task to implement' section — the
    # recommended_action branch (identical purpose, different framing) is
    # removed; it produced a second heading in 10 of 20 recorded prompts.
    if backlog_title and backlog_instructions:
        curriculum_note = (
            f'Curriculum level: P{curriculum_level} — complete THIS priority before attempting any higher-numbered priority.'
            if curriculum_level else ''
        )
        lines += [
            '## Concrete task to implement',
            f'Priority: {backlog_priority}' if backlog_priority else '',
            f'Title: {backlog_title}',
            curriculum_note,
            '',
            backlog_instructions,
            '',
        ]
    elif recommended_action and 'Materialize one' not in recommended_action:
        lines += [
            '## Concrete task to implement',
            recommended_action,
            '',
        ]
    # #1118: surface the frozen claim (informational, never enforced) right
    # after the concrete task — same place regardless of which branch above
    # populated the task, since expected_outcome is orthogonal to backlog vs.
    # recommended_action framing.
    if expected_outcome and expected_outcome.get('claim'):
        lines += [
            '## Expected outcome (frozen claim from the proposal — informational)',
            str(expected_outcome['claim'])[:300],
            '',
        ]

    # #1723(b): Branch discipline, Your instructions, the final-response JSON
    # contract, the tool-name line, and the rendered Mutation surfaces block
    # all moved to OPERATING.md (release root, loaded into the system prompt
    # by the loop-profile loader, #1725) -- kept here they were the same
    # ~2 300 chars repeated on every prompt this issue measured. One pointer
    # line replaces them; declared_tool_names and the pacing advice now live
    # in OPERATING.md's Tools/Iteration budget sections. The budget NUMBER is
    # per-cycle data, not a rule: it is resolved per run (#578/#906) and
    # OPERATING.md, a static file, can only point at it -- so it stays here,
    # in the one place that knows it.
    del declared_tool_names
    lines += [
        f'Iteration budget this cycle: {max_iterations} tool iterations.',
        'Rules: see OPERATING.md in your system prompt.',
        '',
    ]

    # Repair context: injected when previous commit broke tests (closed-loop repair loop)
    if repair_context:
        lines += [
            '',
            '## Repair context — tests failed after your last commit',
            'The smoke test suite ran after your previous commit and FAILED.',
            'You MUST fix the failing tests. Do NOT introduce new failures.',
            '',
            '```',
            repair_context[-1500:],  # keep most recent output (tail)
            '```',
            '',
            'Instructions for this repair turn:',
            '1. Read the traceback above carefully.',
            '2. Edit the file(s) that caused the failure.',
            '3. Verify with: exec("python3 -m pytest tests/ -x -q --tb=short")',
            '4. Commit the fix: git add <file> && git commit -m "fix: repair failing tests"',
            '5. Do NOT exit without at least one commit.',
        ]

    return '\n'.join(lines)


class _NullLock:
    """Sentinel returned by :func:`_acquire_bridge_lock` when ``fcntl`` is
    unavailable (non-POSIX platform). Distinct from ``None`` (which means "the
    lock is held by another process") — a truthy, no-op stand-in so callers can
    treat "locking disabled" and "lock acquired" the same way.
    """

    def close(self) -> None:
        pass


def _acquire_bridge_lock(state_dir: 'Path'):
    """Acquire an exclusive, non-blocking flock on ``<state_dir>/bridge.lock``.

    Defense-in-depth (#680) against concurrent bridge runs: today concurrency
    safety relies solely on systemd's ``Type=oneshot`` single-unit semantics.
    A manual ``python -m nanobot.runtime.bridge`` invocation overlapping a
    timer-triggered cycle (subagent turns can run for up to ~3000s plus repair
    turns) would otherwise race two processes through ``_setup_cycle_branch``/
    ``_git_cmd`` on the same shared checkout — ``checkout -B``/``reset --hard``/
    ``commit``/``push`` from two cycles could interleave and corrupt it.

    Returns an open file handle holding the lock — the caller must keep it
    open for the lifetime of the cycle and ``close()`` it to release — or
    ``None`` if another process already holds it. On platforms without
    ``fcntl`` (non-POSIX; the eeepc host is always Linux), logs a warning and
    returns a :class:`_NullLock` so callers proceed without locking rather
    than hard-failing.
    """
    if fcntl is None:
        print('bridge: fcntl unavailable on this platform; skipping concurrency lock')
        return _NullLock()
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / 'bridge.lock'
    handle = open(lock_path, 'a+')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # BlockingIOError (lock held) is an OSError subclass; any other flock
        # failure is treated the same way — fail closed, do not proceed.
        handle.close()
        return None
    return handle


async def main():
    """Thin entry point: honour the disabled switch, take the concurrency
    lock, run the cycle, release.

    The actual bridge logic lives in :func:`_main_impl`; this wrapper exists
    solely so the lock (#680) covers the whole cycle via try/finally without
    reindenting ``_main_impl``'s body. The ``BRIDGE_ENABLED`` check stays here
    (ahead of the lock) so a disabled bridge still never touches ``STATE_DIR``
    at all — see ``tests/test_bridge_wrapper.py::test_wrapper_runs_disabled_without_error``.
    """
    if not BRIDGE_ENABLED:
        print('bridge_disabled')
        return 0

    lock_handle = _acquire_bridge_lock(STATE_DIR)
    if lock_handle is None:
        print('bridge: another run holds the lock (bridge.lock); exiting cleanly')
        return 0
    cycle_cost = CycleCostSampler()
    cycle_cost_started = False
    try:
        try:
            from nanobot import crash_record as _run_record
            _run_record.set_run_metadata({"bridge_enabled": True})
        except Exception:
            pass
        try:
            cycle_cost.start("bridge-run")
            cycle_cost_started = True
        except Exception:
            pass
        return await _main_impl()
    finally:
        if cycle_cost_started:
            try:
                measurement = cycle_cost.finish()
            except Exception as exc:
                measurement = {
                    "state": "probe_unavailable",
                    "value": None,
                    "unit": "cycle",
                    "details": f"cycle cost probe failed: {type(exc).__name__}",
                }
            try:
                append_event(STATE_DIR, {
                    "phase": "cycle_cost",
                    "cycle_id": cycle_cost.cycle_id or "bridge-run",
                    "measurement": measurement,
                })
            except Exception:
                pass
        try:
            lock_handle.close()
        except Exception:
            pass


async def _main_impl():
    # #1356: the per-run ``hypotheses/backlog.json`` snapshot (#913) is
    # retired. Its only source was the request queue minus handled markers;
    # one request per cycle, proposed in one run and executed in the next, so
    # the snapshot alternated between "the request this loop just wrote for
    # itself" and empty — never a backlog. Each transient entry minted a
    # ``hypothesis-llm-proposer-cycle-*`` lifecycle row (82 of the 100 rows
    # #1346 found orphaned). durable.json (strategist) is the hypothesis feed.
    return await _main_impl_body()


def _pickup_staged_promotions(repo_root: 'Path', state_dir: 'Path') -> int:
    """Integrate curator-staged promotions into main as one commit AND push it. (#1001, #1209)

    Called at a safe cycle-start boundary: bridge lock held, HEAD on clean main.
    Reads ``state_dir/curator/staged/manifest.json``, copies fact payloads into
    the repo checkout, appends index lines, merges staged reflector v2 lesson
    cards into ``lessons/lessons.yaml`` (``kind == LESSONS_KIND``), validates
    paths via ``_validate_mutation_surfaces`` (the script-surface gate — NOT
    ``_classify_mutation_surface``, which would incorrectly deny
    ``memory/facts/release-promotion-metadata.md`` via the 'promotion' token
    match in ``_is_runtime_deny``), commits on main, pushes to ``origin/main``
    (a plain, never-forced push), then clears staging only after the push.

    The push is what makes the commit durable (#1209): the cycle branch is cut
    from ``origin/main`` and the integration step runs ``checkout -B main
    <origin base>``, so a commit left on local ``main`` only is orphaned two
    minutes later — on the host six of seven pickup commits were dangling
    (#986) while the journal said "committed N fact(s) on main". If the push is
    rejected (or there is no ``origin``), the commit is dropped with
    ``reset --hard <pre-commit sha>``, staging is retained for the next cycle,
    and every item is recorded ``pickup_deferred`` in ``decisions.jsonl``;
    on success every item is recorded ``promoted`` with the pushed sha.

    Idempotent: if a payload file is missing but the manifest entry remains,
    the entry is skipped (already applied from a prior retry); a manifest whose
    entries are all already applied is cleared without a commit.

    Returns the number of facts plus lesson cards pushed (0 = nothing to do).
    Fail-open: any unexpected error is printed and 0 is returned so the normal
    cycle is never blocked by a pickup failure.
    """
    import subprocess as _sp_pick
    try:
        from nanobot.runtime.knowledge_curator import (
            LESSONS_KIND,
            LESSONS_REL,
            _fact_path,
            apply_staged_lesson_cards,
            clear_staged_manifest,
            load_staged_manifest,
            record_pickup_outcome,
        )
    except Exception as _e:
        print(f'bridge: staged pickup: import failed ({_e}); skipping')
        return 0
    try:
        entries = load_staged_manifest(state_dir)
        if not entries:
            return 0
        staged_dir = state_dir / 'curator' / 'staged'
        git = _git_cmd(repo_root)
        changed_files: list[str] = []
        applied_lesson_ids: list[str] = []
        fact_ids: list[str] = []
        loose_lesson_ids: list[str] = []
        # Filter unsupported entries before any validation (#1094 tier-2).
        # overlap_flag=True means zero keyword overlap between fact and support_claim;
        # these entries are kept in staging for audit but never committed to main.
        unsupported = [
            e for e in entries
            if e.get('overlap_flag') or e.get('verification_status') == 'unsupported'
        ]
        entries = [
            e for e in entries
            if not (e.get('overlap_flag') or e.get('verification_status') == 'unsupported')
        ]
        if unsupported:
            print(
                f'bridge: staged pickup: skipping {len(unsupported)} unsupported entry/entries '
                f'(overlap_flag=True): {", ".join(str(e.get("path")) for e in unsupported)}'
            )
        if not entries:
            return 0
        # Validate the complete manifest before touching the shared checkout.
        # This prevents a malformed entry from partially materializing facts.
        for entry in entries:
            rel = str(entry.get('path') or '').replace('\\', '/')
            slug = str(entry.get('payload_file') or '')
            if str(entry.get('kind') or '') == LESSONS_KIND:
                path_ok = rel == LESSONS_REL
            elif str(entry.get('kind') or '') == 'loose_lesson':
                source_rel = str(entry.get('source_path') or '').replace('\\', '/')
                rel_parts = Path(rel).parts
                source_parts = Path(source_rel).parts
                path_ok = (
                    rel.startswith('lessons/archive/loose/')
                    and rel_parts[:3] == ('lessons', 'archive', 'loose')
                    and len(rel_parts) == 4
                    and rel_parts[3].endswith('.md')
                    and source_rel.startswith('lessons/')
                    and source_parts[:1] == ('lessons',)
                    and len(source_parts) == 2
                    and source_parts[1].endswith('.md')
                )
            else:
                path_ok = _fact_path(rel) is not None
            if not rel or not path_ok or not slug or Path(slug).name != slug:
                print(f'bridge: staged pickup: invalid manifest entry; staging retained: {entry!r}')
                return 0
        snapshot_paths: set[Path] = set()
        for entry in entries:
            rel = str(entry.get('path') or '').replace('\\', '/')
            snapshot_paths.add(repo_root / rel)
            if str(entry.get('action') or '') == 'create':
                index_rel = str(entry.get('index_rel') or '').replace('\\', '/')
                if index_rel:
                    snapshot_paths.add(repo_root / index_rel)
            source_rel = str(entry.get('source_path') or '').replace('\\', '/')
            if source_rel:
                snapshot_paths.add(repo_root / source_rel)
        snapshots = {path: path.read_bytes() if path.exists() else None for path in snapshot_paths}

        def _rollback_pickup() -> None:
            for path, original in snapshots.items():
                try:
                    if original is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(original)
                except Exception:
                    pass

        for entry in entries:
            rel = str(entry.get('path') or '').replace('\\', '/')
            slug = str(entry.get('payload_file') or '')
            action = str(entry.get('action') or '')
            index_line = str(entry.get('index_line') or '')
            index_rel = str(entry.get('index_rel') or '')
            if not rel or not slug:
                continue
            payload_path = staged_dir / slug
            if str(entry.get('kind') or '') == LESSONS_KIND:
                # #1209: reflector v2 cards are merged into the checkout's store
                # here, at the boundary, instead of being written by the curator
                # into a working tree the next reset --hard discards.
                if not payload_path.is_file():
                    continue  # payload already consumed by a prior pickup
                _applied = apply_staged_lesson_cards(
                    repo_root, json.loads(payload_path.read_text(encoding='utf-8')), state_dir=state_dir,
                )
                if _applied:
                    applied_lesson_ids.extend(_applied)
                    if rel not in changed_files:
                        changed_files.append(rel)
                continue
            if not payload_path.is_file():
                # Already applied on a prior retry — skip but count as applied.
                if (repo_root / rel).exists():
                    changed_files.append(rel)
                    fact_ids.append(str(entry.get('lesson_id') or rel))
                continue
            if str(entry.get('kind') or '') == 'loose_lesson':
                loose_lesson_ids.append(str(entry.get('lesson_id') or rel))
            else:
                fact_ids.append(str(entry.get('lesson_id') or rel))
            target = repo_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload_path.read_bytes())
            changed_files.append(rel)
            source_rel = str(entry.get('source_path') or '').replace('\\', '/')
            if source_rel:
                source = repo_root / source_rel
                if source.exists():
                    source.unlink()
                    changed_files.append(source_rel)
            if action == 'create' and index_line and index_rel:
                index_path = repo_root / index_rel
                index_path.parent.mkdir(parents=True, exist_ok=True)
                existing_index = index_path.read_text(encoding='utf-8') if index_path.exists() else ''
                if index_line.rstrip() not in existing_index.splitlines():
                    with index_path.open('a', encoding='utf-8') as _fh:
                        _fh.write('\n' + index_line.rstrip() + '\n')
                    if index_rel not in changed_files:
                        changed_files.append(index_rel)
        if not changed_files:
            # Every entry was already applied (retry after a pickup that
            # committed but whose clear did not run, or cards already present).
            # Clear it so the manifest does not re-run as a no-op every cycle.
            clear_staged_manifest(state_dir, retain_overlap_flag=True)
            print('bridge: staged pickup: nothing to apply; staging cleared')
            return 0
        # Validate via _validate_mutation_surfaces (script-surface gate only).
        # memory/facts/* paths are allowed; no _is_runtime_deny applied here.
        violations = _validate_mutation_surfaces(changed_files)
        if violations:
            _rollback_pickup()
            print(f'bridge: staged pickup: surface violation(s) — aborting pickup, staging retained: {violations}')
            return 0
        n_facts = sum(1 for f in changed_files if f.startswith(('memory/facts/', 'docs/facts/')))
        n_cards = len(applied_lesson_ids)
        n_loose = len(loose_lesson_ids)
        commit_msg = f'curator: promote {n_facts} fact(s), {n_cards} lesson card(s), and {n_loose} loose lesson(s) from staging (#1001, #1209)'
        pre_sha = _sp_pick.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        add_r = _sp_pick.run(git + ['add'] + changed_files, capture_output=True, text=True)
        if add_r.returncode != 0:
            _rollback_pickup()
            print(f'bridge: staged pickup: git add failed: {add_r.stderr[:200]}')
            return 0
        commit_r = _sp_pick.run(git + ['commit', '-m', commit_msg], capture_output=True, text=True)
        if commit_r.returncode != 0:
            _sp_pick.run(git + ['reset', 'HEAD'] + changed_files, capture_output=True)
            _rollback_pickup()
            print(f'bridge: staged pickup: git commit failed: {commit_r.stderr[:200]}')
            return 0
        # #1209: the commit is durable only once origin/main carries it. A plain
        # (never forced) push: a fast-forward also carries any earlier commit
        # left on local main (e.g. a bridge lesson commit whose own push
        # failed); a non-fast-forward means the remote moved and is rejected.
        all_ids = fact_ids + applied_lesson_ids + loose_lesson_ids
        remote_r = _sp_pick.run(git + ['remote', 'get-url', 'origin'], capture_output=True, text=True)
        if remote_r.returncode != 0:
            push_error = 'no origin remote configured'
        else:
            push_r = _sp_pick.run(git + ['push', 'origin', 'main'], capture_output=True, text=True)
            push_error = '' if push_r.returncode == 0 else (
                (push_r.stderr or push_r.stdout).strip().splitlines()[-1:] or [f'exit {push_r.returncode}']
            )[0][:200]
        if push_error:
            if pre_sha:
                _sp_pick.run(git + ['reset', '--hard', pre_sha], capture_output=True)
            else:
                _rollback_pickup()
            print(
                f'bridge: staged pickup: push to origin/main failed ({push_error}); '
                f'commit dropped, staging retained for retry (#1209)'
            )
            record_pickup_outcome(
                state_dir, all_ids, 'pickup_deferred',
                f'push to origin/main failed: {push_error}',
            )
            return 0
        new_sha = _sp_pick.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        # Clear staging only after the commit is on origin/main.
        # Preserve unsupported entries (overlap_flag=True) for audit (#1094).
        clear_staged_manifest(state_dir, retain_overlap_flag=True)
        record_pickup_outcome(
            state_dir, fact_ids, 'promoted', f'pushed to origin/main as {new_sha[:12]}',
        )
        record_pickup_outcome(
            state_dir, applied_lesson_ids, 'promoted',
            f'pushed to origin/main as {new_sha[:12]}', LESSONS_REL,
        )
        record_pickup_outcome(
            state_dir, loose_lesson_ids, 'promoted',
            f'pushed to origin/main as {new_sha[:12]}', 'lessons/archive/loose',
        )
        print(
            f'bridge: staged pickup: pushed {n_facts} fact(s), {n_cards} lesson card(s), '
            f'and {n_loose} loose lesson(s) to origin/main {new_sha[:12]} (#1209)'
        )
        return n_facts + n_cards + n_loose
    except Exception as _exc:
        print(f'bridge: staged pickup: unexpected error ({_exc}); staging retained for retry')
        return 0


def _write_diary_open_entry(repo_root: 'Path', state_dir: 'Path', cycle_id: str, task_title: str) -> dict:
    """ADR-028 rules 2-3 (#1811): write and durably integrate this cycle's
    opening diary entry BEFORE the cycle branch exists.

    Called at the same safe cycle-start boundary as
    :func:`_pickup_staged_promotions` (bridge lock held, HEAD on clean
    ``main``) -- immediately after it, per the architect's review: #1811
    does not need a carve-out in the INTEGRATION step at all. The curator's
    staged-pickup function already solved "survive whatever happens to the
    cycle branch" the same way #1209 fixed it for fact/lesson promotions —
    commit on main, push immediately, roll back on push failure — and that
    solution generalizes here without change in shape.

    Rule 2 (entry written at step one, not step nine) and rule 3 (the diary
    path integrates independently of the code verdict) both fall out of
    WHERE this runs, not from special-casing WHAT happens to it: there is no
    cycle branch, no gate, and no code commit yet when this executes, so
    there is no verdict for the diary write to ride alongside or need
    protecting from. This is why AC 2/3/5 (survives gate rejection, survives
    truncated/gateway-failed/dead-on-LLM-call, and the code verdict is
    unaffected) hold by construction rather than by measurement — see the
    PR body for the replay this issue's AC 7 still asks for.

    ``_is_blocked_filename`` — the same filename scan
    :func:`_auto_commit_uncommitted_work` already performs, reused unchanged
    per ADR-028 rule 3's own text — is checked before anything is written;
    a diary path that somehow matched it is refused, not silently skipped.

    Returns ``{"outcome": str, "commit_sha": str | None}``; ``outcome`` is
    one of ``cycle_ledger.VALID_DIARY_OPEN_OUTCOMES``. Never raises and
    never blocks the cycle -- every branch is fail-open and journalled
    (#1811 AC: "a silent no-op path is a defect, not an acceptable branch").
    """
    import subprocess as _sp_diary

    from nanobot.runtime import day_diary
    from nanobot.runtime.cycle_ledger import record_diary_open_entry

    # ADR-029 (#1831, #1958): "what day is it" for the diary is decided in
    # exactly ONE place -- day_diary._today() (nanobot/runtime/day_diary.py) --
    # resolved on host-local time via day_key.day_key(). This call site does
    # not decide a clock itself and must not gain its own
    # date.today()/datetime.now() call.
    relpath = day_diary.diary_relpath()
    if _is_blocked_filename(relpath):
        record_diary_open_entry(state_dir, cycle_id, 'refused', None, f'blocked filename pattern: {relpath}')
        print(f'bridge: diary open entry: refused ({relpath} matches a blocked filename pattern)')
        return {'outcome': 'refused', 'commit_sha': None}

    target = repo_root / relpath
    try:
        existing = target.read_text(encoding='utf-8') if target.is_file() else None
        base_content = existing if existing is not None else day_diary.new_day_file()
        entry_text = (task_title or '').strip() or '(no task title)'
        new_content = day_diary.append_entry(base_content, entry_text)
    except ValueError as exc:
        record_diary_open_entry(state_dir, cycle_id, 'malformed', None, str(exc))
        print(f'bridge: diary open entry: skipped ({exc})')
        return {'outcome': 'malformed', 'commit_sha': None}
    except Exception as exc:
        record_diary_open_entry(state_dir, cycle_id, 'malformed', None, f'unexpected error reading diary: {exc}')
        return {'outcome': 'malformed', 'commit_sha': None}

    git = _git_cmd(repo_root)
    try:
        pre_sha = _sp_diary.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_content, encoding='utf-8')
        add_r = _sp_diary.run(git + ['add', '--', relpath], capture_output=True, text=True)
        if add_r.returncode != 0:
            if existing is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(existing, encoding='utf-8')
            record_diary_open_entry(state_dir, cycle_id, 'commit_failed', None, f'git add failed: {add_r.stderr[:200]}')
            return {'outcome': 'commit_failed', 'commit_sha': None}
        commit_msg = f'diary: cycle {cycle_id} opening entry (ADR-028)'
        commit_r = _sp_diary.run(git + ['commit', '-m', commit_msg], capture_output=True, text=True)
        if commit_r.returncode != 0:
            # Unstage AND restore the working tree -- a failed commit must
            # not leave main dirty, or the very next cycle's
            # _setup_cycle_branch fails its own clean-tree precondition.
            _sp_diary.run(git + ['reset', 'HEAD', '--', relpath], capture_output=True, text=True)
            if existing is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(existing, encoding='utf-8')
            record_diary_open_entry(state_dir, cycle_id, 'commit_failed', None, f'git commit failed: {commit_r.stderr[:200]}')
            return {'outcome': 'commit_failed', 'commit_sha': None}
        remote_r = _sp_diary.run(git + ['remote', 'get-url', 'origin'], capture_output=True, text=True)
        if remote_r.returncode != 0:
            push_error = 'no origin remote configured'
        else:
            push_r = _sp_diary.run(git + ['push', 'origin', 'main'], capture_output=True, text=True)
            push_error = '' if push_r.returncode == 0 else (
                (push_r.stderr or push_r.stdout).strip().splitlines()[-1:] or [f'exit {push_r.returncode}']
            )[0][:200]
        if push_error:
            if pre_sha:
                _sp_diary.run(git + ['reset', '--hard', pre_sha], capture_output=True, text=True)
            record_diary_open_entry(state_dir, cycle_id, 'push_failed', None, f'push to origin/main failed: {push_error}')
            print(f'bridge: diary open entry: push failed ({push_error}); commit dropped')
            return {'outcome': 'push_failed', 'commit_sha': None}
        new_sha = _sp_diary.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        record_diary_open_entry(state_dir, cycle_id, 'integrated', new_sha, '')
        print(f'bridge: diary open entry: pushed to origin/main {new_sha[:12]} (#1810/#1811)')
        return {'outcome': 'integrated', 'commit_sha': new_sha}
    except Exception as exc:
        record_diary_open_entry(state_dir, cycle_id, 'commit_failed', None, f'unexpected error: {exc}')
        print(f'bridge: diary open entry: unexpected error ({exc})')
        return {'outcome': 'commit_failed', 'commit_sha': None}


def _write_diary_plan_block(
    repo_root: 'Path', state_dir: 'Path', cycle_id: str, plan_text: str,
    *, iterations_planned: 'int | None' = None,
) -> dict:
    """#1852 (ADR-031 rule 5), ADR-035 rule 1: write the planning session's
    plan into today's diary as a new dated entry above the previous ones
    (never replacing the block wholesale -- see
    :func:`day_diary.append_plan_entry`), and integrate it on its own
    verdict -- the same carve-out :func:`_write_diary_open_entry` already
    established for ADR-028 rule 3, applied to the plan block instead of
    the entries list.

    Mirrors :func:`_write_diary_open_entry`'s subprocess shape exactly
    (commit on main, push immediately, roll back on push failure); the two
    write different regions of the same file and never race each other --
    this function's caller runs them sequentially within one bridge
    invocation, never concurrently.

    Returns ``{"outcome": str, "commit_sha": str | None}``; ``outcome`` is
    one of ``cycle_ledger.VALID_PLANNING_OUTCOMES``. Never raises.
    """
    import subprocess as _sp_plan

    from nanobot.runtime import day_diary

    relpath = day_diary.diary_relpath()
    if _is_blocked_filename(relpath):
        return {'outcome': 'refused', 'commit_sha': None, 'reason': f'blocked filename pattern: {relpath}'}

    target = repo_root / relpath
    try:
        existing = target.read_text(encoding='utf-8') if target.is_file() else None
        base_content = existing if existing is not None else day_diary.new_day_file()
        new_content = day_diary.append_plan_entry(
            base_content, plan_text, cycle_id=cycle_id, iterations_planned=iterations_planned,
        )
    except ValueError as exc:
        return {'outcome': 'malformed', 'commit_sha': None, 'reason': str(exc)}
    except Exception as exc:
        return {'outcome': 'malformed', 'commit_sha': None, 'reason': f'unexpected error reading diary: {exc}'}

    git = _git_cmd(repo_root)
    try:
        pre_sha = _sp_plan.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_content, encoding='utf-8')
        add_r = _sp_plan.run(git + ['add', '--', relpath], capture_output=True, text=True)
        if add_r.returncode != 0:
            if existing is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(existing, encoding='utf-8')
            return {'outcome': 'commit_failed', 'commit_sha': None, 'reason': f'git add failed: {add_r.stderr[:200]}'}
        commit_msg = f'diary: cycle {cycle_id} plan (ADR-031)'
        commit_r = _sp_plan.run(git + ['commit', '-m', commit_msg], capture_output=True, text=True)
        if commit_r.returncode != 0:
            _sp_plan.run(git + ['reset', 'HEAD', '--', relpath], capture_output=True, text=True)
            if existing is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(existing, encoding='utf-8')
            return {'outcome': 'commit_failed', 'commit_sha': None, 'reason': f'git commit failed: {commit_r.stderr[:200]}'}
        remote_r = _sp_plan.run(git + ['remote', 'get-url', 'origin'], capture_output=True, text=True)
        if remote_r.returncode != 0:
            push_error = 'no origin remote configured'
        else:
            push_r = _sp_plan.run(git + ['push', 'origin', 'main'], capture_output=True, text=True)
            push_error = '' if push_r.returncode == 0 else (
                (push_r.stderr or push_r.stdout).strip().splitlines()[-1:] or [f'exit {push_r.returncode}']
            )[0][:200]
        if push_error:
            if pre_sha:
                _sp_plan.run(git + ['reset', '--hard', pre_sha], capture_output=True, text=True)
            return {'outcome': 'push_failed', 'commit_sha': None, 'reason': f'push to origin/main failed: {push_error}'}
        new_sha = _sp_plan.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        print(f'bridge: diary plan block: pushed to origin/main {new_sha[:12]} (#1852)')
        return {'outcome': 'integrated', 'commit_sha': new_sha, 'reason': ''}
    except Exception as exc:
        return {'outcome': 'commit_failed', 'commit_sha': None, 'reason': f'unexpected error: {exc}'}


def _should_regenerate_skills_index(repo_root: 'Path', files_changed: 'list[str]') -> bool:
    """#1857 follow-up: whether an integrated cycle should attempt a
    ``skills/index.md`` regeneration -- either this cycle's OWN diff
    touched ``skills/``, OR the index does not exist yet at all.

    The ``files_changed``-only gate #1857 shipped with left a bootstrap
    gap: the resident catalogue leaves every prompt the moment this
    release deploys, but ``skills/index.md`` is born only on the FIRST
    later cycle whose own diff happens to touch ``skills/``.
    Skill-touching cycles are rare (two renames in the loop's whole
    history), so that gap could run for days with discovery pointed at a
    file that does not exist -- a strict regression from the resident
    catalogue it replaced. Checking for absence here closes it without
    weakening the no-bookkeeping-commit property: the caller's own
    :func:`_regenerate_skills_index_if_needed` still no-ops (no commit)
    once the file exists and its content already matches.

    Extracted to its own function -- like :func:`_write_post_cycle_censuses`
    -- so this gating decision is directly unit-testable (a missing index
    with an unrelated diff must return True; an existing, current index
    with the same diff must return False) rather than only reachable
    through a full, untestable cycle run.
    """
    try:
        from nanobot.runtime.skills_index import INDEX_RELPATH
        if not (Path(repo_root) / INDEX_RELPATH).is_file():
            return True
    except Exception:
        pass
    return any(f.startswith('skills/') for f in files_changed)


def _regenerate_skills_index_if_needed(repo_root: 'Path', files_changed: 'list[str]') -> dict:
    """#1857: after a cycle that touched ``skills/`` integrates, regenerate
    ``skills/index.md`` from the now-current skills directory and commit it
    directly to main -- the harness-owned, never-hand-maintained path
    AC 3's "replace the catalogue with the obligation plus the index"
    depends on. See ``nanobot.runtime.skills_index``'s module docstring for
    why the loop itself never writes this file.

    Called AFTER integration (unlike the diary's write, which precedes the
    cycle branch): this reads the skills directory post-merge, on main, so
    the regenerated index reflects exactly what just landed. The caller
    gates this on *files_changed* (this cycle's own diff) touching
    ``skills/``, OR the index not existing yet at all (bootstrap gap --
    skills-touching cycles are rare, and the resident catalogue leaves the
    prompt the moment this ships, so the file-changed gate alone left a
    days-long window with neither channel present). Either way, a cycle
    whose regeneration produces no actual content change still makes no
    bookkeeping-only commit -- :func:`write_skills_index_if_changed`'s own
    no-op contract.

    Returns ``{"outcome": str, "commit_sha": str | None}``. ``outcome`` is
    one of ``"unchanged"`` (nothing to write), ``"integrated"``,
    ``"commit_failed"``, ``"push_failed"``. Never raises.
    """
    import subprocess as _sp_skills

    from nanobot.runtime.skills_index import INDEX_RELPATH, write_skills_index_if_changed

    try:
        if not write_skills_index_if_changed(repo_root):
            return {'outcome': 'unchanged', 'commit_sha': None}
        git = _git_cmd(repo_root)
        pre_sha = _sp_skills.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        add_r = _sp_skills.run(git + ['add', '--', INDEX_RELPATH], capture_output=True, text=True)
        if add_r.returncode != 0:
            return {'outcome': 'commit_failed', 'commit_sha': None, 'reason': f'git add failed: {add_r.stderr[:200]}'}
        commit_r = _sp_skills.run(
            git + ['commit', '-m', 'chore: regenerate skills/index.md (#1857)'],
            capture_output=True, text=True,
        )
        if commit_r.returncode != 0:
            _sp_skills.run(git + ['reset', 'HEAD', '--', INDEX_RELPATH], capture_output=True, text=True)
            _sp_skills.run(git + ['checkout', '--', INDEX_RELPATH], capture_output=True, text=True)
            return {'outcome': 'commit_failed', 'commit_sha': None, 'reason': f'git commit failed: {commit_r.stderr[:200]}'}
        push_r = _sp_skills.run(git + ['push', 'origin', 'main'], capture_output=True, text=True)
        if push_r.returncode != 0:
            if pre_sha:
                _sp_skills.run(git + ['reset', '--hard', pre_sha], capture_output=True, text=True)
            push_error = ((push_r.stderr or push_r.stdout).strip().splitlines()[-1:] or [f'exit {push_r.returncode}'])[0][:200]
            return {'outcome': 'push_failed', 'commit_sha': None, 'reason': f'push to origin/main failed: {push_error}'}
        new_sha = _sp_skills.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        print(f'bridge: skills/index.md regenerated, pushed to origin/main {new_sha[:12]} (#1857)')
        return {'outcome': 'integrated', 'commit_sha': new_sha}
    except Exception as exc:
        return {'outcome': 'commit_failed', 'commit_sha': None, 'reason': f'unexpected error: {exc}'}


def _parse_planner_final_response(raw_result: str) -> tuple[dict[str, Any] | None, str, str | None, str | None]:
    """Parse only a whole JSON object or a single terminal JSON fence.

    Returns parsed object, parse mode, optional format violation, and malformed
    reason. Per architect decision #1903/#1925, prose may prefix one terminal
    fence as a recorded format violation, but prose/object extraction is not
    allowed and fenced examples inside reasoning are not treated as plans.
    """
    import json as _json

    try:
        parsed = _json.loads(raw_result)
    except _json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed, "strict", None, None
    if parsed is not None:
        return None, "malformed", None, "invalid_json"

    fence = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)```", re.IGNORECASE | re.DOTALL)
    blocks = list(fence.finditer(raw_result))
    if not blocks:
        if "```" in raw_result:
            return None, "malformed", None, "truncated"
        # Distinguish embedded JSON examples from plain prose without ever
        # accepting them as plans.
        try:
            decoder = _json.JSONDecoder()
            for match in re.finditer(r"\{", raw_result):
                decoder.raw_decode(raw_result[match.start():])
                return None, "malformed", None, "unfenced_embedded"
        except _json.JSONDecodeError:
            pass
        return None, "malformed", None, "invalid_json"
    if len(blocks) > 1:
        return None, "malformed", None, "multiple_blocks"
    block = blocks[0]
    if raw_result[block.end():].strip():
        return None, "malformed", None, "text_after_block"
    prefix = raw_result[:block.start()]
    body = block.group(1)
    try:
        parsed = _json.loads(body)
    except _json.JSONDecodeError:
        return None, "malformed", None, "truncated"
    if not isinstance(parsed, dict):
        return None, "malformed", None, "invalid_json"
    # A complete JSON value with the wrong shape is not truncation.
    return parsed, "fenced", "prose_prefix" if prefix.strip() else None, None


def _begin_bridge_cycle_parent(state_dir: 'Path') -> str:
    """Close only verified prior bridge work, then open a fresh owner."""
    from nanobot.runtime import intent_journal

    snapshot = intent_journal.read_route_parent_state(state_dir, "bridge.cycle")
    if snapshot is not None and snapshot.route_status == "active":
        if snapshot.parent_status != "active" or snapshot.parent_consumed:
            raise intent_journal.JournalCorruptError("active bridge-cycle route has inconsistent parent state")
        if snapshot.active_operation_id is not None or snapshot.has_unresolved_attempts:
            raise intent_journal.JournalUnavailableError(
                "bridge-cycle owner has unresolved operation attempts; holding before dispatch",
            )
        if snapshot.has_attempt_evidence:
            raise intent_journal.JournalUnavailableError(
                "bridge-cycle operation history requires its owner-specific recovery contract",
            )
        if snapshot.no_execution_receipt is not None:
            cycle_id, outcome = snapshot.no_execution_receipt
            if not snapshot.parent_started:
                raise intent_journal.JournalCorruptError("no-execution receipt belongs to an unstarted parent")
            if not intent_journal.close_route_parent(
                state_dir, "bridge.cycle", snapshot.owner_id,
                no_execution_cycle_id=cycle_id, no_execution_outcome=outcome,
            ):
                raise intent_journal.JournalUnavailableError("no-execution parent close could not be verified")
        elif snapshot.phase_receipts or snapshot.parent_started:
            _recover_completed_bridge_phase_prefix(state_dir, snapshot)

        closed = intent_journal.read_route_parent_state(state_dir, "bridge.cycle")
        if closed is None or closed.owner_id != snapshot.owner_id or closed.route_status != "closed":
            raise intent_journal.JournalUnavailableError("prior bridge-cycle owner closure readback failed")

    with intent_journal.bridge_cycle_parent_context(state_dir) as owner_id:
        return owner_id



def _recover_completed_bridge_phase_prefix(state_dir: 'Path', snapshot) -> None:
    """Reconcile a completed checkpoint prefix; never infer task settlement or retry."""
    from nanobot.runtime import intent_journal, phase_checkpoint

    try:
        if not snapshot.parent_started or snapshot.no_execution_receipt is not None:
            raise intent_journal.JournalCorruptError("bridge-cycle phase recovery lifecycle is inconsistent")
        if snapshot.active_operation_id is not None or snapshot.has_attempt_evidence or snapshot.has_unresolved_attempts:
            raise intent_journal.JournalUnavailableError("bridge-cycle phase recovery has attempt evidence")
        checkpoint = phase_checkpoint.verify_completed_phase(
            state_dir, owner_id=snapshot.owner_id,
            cycle_id=(snapshot.phase_receipts[-1][0] if snapshot.phase_receipts else _checkpoint_cycle_id(state_dir, snapshot.owner_id)),
            repo_root=Path(state_dir).parent / 'eeebot-self-evolving',
        )
        phases = ("post_execution", "smoke_gate", "integration")
        if checkpoint.phase != "integration":
            raise intent_journal.JournalUnavailableError(
                "selected bridge phase prefix is incomplete; hold same owner without new dispatch",
            )
        if checkpoint.phase not in phases:
            raise intent_journal.JournalUnavailableError("reflection or unknown phase is not bridge-cycle recoverable")
        cycle_receipts = [item for item in snapshot.phase_receipts if item[0] == checkpoint.cycle_id]
        if len(cycle_receipts) != len(snapshot.phase_receipts):
            raise intent_journal.JournalUnavailableError("bridge-cycle owner contains receipts for a different cycle")
        observed_phases = [phase for _cycle, phase, _head in cycle_receipts]
        expected_previous = list(phases[:phases.index(checkpoint.phase)])
        if observed_phases not in (expected_previous, expected_previous + [checkpoint.phase]):
            raise intent_journal.JournalUnavailableError("bridge-cycle receipts do not match a completed phase prefix")
        phase_heads = {phase: head for _cycle, phase, head in cycle_receipts}
        if checkpoint.phase in phase_heads:
            if phase_heads[checkpoint.phase] != checkpoint.head_sha:
                raise intent_journal.JournalUnavailableError("checkpoint head differs from its consumed phase receipt")
        else:
            intent_journal.consume_bridge_cycle_phase(
                state_dir, snapshot.owner_id, cycle_id=checkpoint.cycle_id,
                phase=checkpoint.phase, checkpoint_head_sha=checkpoint.head_sha,
                checkpoint_status="complete",
            )
            phase_heads[checkpoint.phase] = checkpoint.head_sha
        if not intent_journal.close_route_parent(
            state_dir, "bridge.cycle", snapshot.owner_id, cycle_id=checkpoint.cycle_id,
            required_phase_heads={phase: phase_heads[phase] for phase in phases if phase in phase_heads},
        ):
            raise intent_journal.JournalUnavailableError("verified bridge-cycle phase prefix close failed")
    except phase_checkpoint.CheckpointError as exc:
        raise intent_journal.JournalUnavailableError(
            f"bridge-cycle checkpoint recovery remains held ({type(exc).__name__})",
        ) from exc


def _checkpoint_cycle_id(state_dir: 'Path', owner_id: str) -> str:
    from nanobot.runtime import phase_checkpoint

    checkpoint = phase_checkpoint.load_checkpoint(state_dir, owner_id=owner_id)
    if checkpoint is None:
        raise phase_checkpoint.CheckpointHeldError("bridge-cycle checkpoint is missing")
    return checkpoint.cycle_id



def _close_bridge_no_execution(
    state_dir: 'Path', owner_id: str, cycle_id: str, outcome: str,
) -> None:
    """Record and close one explicit bridge terminal with no executor phase."""
    from nanobot.runtime import intent_journal

    intent_journal.consume_bridge_cycle_no_execution(
        state_dir, owner_id, cycle_id=cycle_id, outcome=outcome,
    )
    if not intent_journal.close_route_parent(
        state_dir, "bridge.cycle", owner_id,
        no_execution_cycle_id=cycle_id, no_execution_outcome=outcome,
    ):
        raise intent_journal.JournalUnavailableError(
            "bridge no-execution parent close was not verified",
        )


def _close_bridge_duplicate_suppressed(
    state_dir: 'Path', owner_id: str, cycle_id: str,
) -> None:
    """Close an empty bridge owner after a conclusively detected duplicate."""
    _close_bridge_no_execution(
        state_dir, owner_id, cycle_id, "duplicate_suppressed",
    )


def _begin_bridge_checkpoint_phase(
    state_dir: 'Path', owner_id: str, *, cycle_id: str, branch: str,
    base_sha: str, head_sha: str, phase: str, repo_root: 'Path',
) -> None:
    from nanobot.runtime import phase_checkpoint

    phase_checkpoint.begin_phase(
        state_dir, owner_id=owner_id, cycle_id=cycle_id, branch=branch,
        base_sha=base_sha, head_sha=head_sha, phase=phase, repo_root=repo_root,
    )


def _begin_bridge_post_execution_checkpoint(
    state_dir: 'Path', owner_id: str, *, cycle_id: str, branch: str,
    integration_base_sha: str, repo_root: 'Path',
) -> str:
    """Admit post-execution work against the verified retained cycle tip."""
    from nanobot.runtime import phase_checkpoint

    retained_tip = phase_checkpoint.verified_local_branch_tip(
        repo_root, branch=branch, expected_base=integration_base_sha,
    )
    _begin_bridge_checkpoint_phase(
        state_dir, owner_id, cycle_id=cycle_id, branch=branch,
        base_sha=integration_base_sha, head_sha=retained_tip,
        phase='post_execution', repo_root=repo_root,
    )
    return retained_tip


def _complete_bridge_checkpoint_phase(
    state_dir: 'Path', owner_id: str, *, cycle_id: str, branch: str,
    base_sha: str, head_sha: str, phase: str, repo_root: 'Path',
    smoke_gate_result: dict | None = None,
    integration_receipt: dict | None = None,
) -> str:
    from nanobot.runtime import intent_journal, phase_checkpoint

    completed = phase_checkpoint.complete_phase(
        state_dir, owner_id=owner_id, cycle_id=cycle_id, branch=branch,
        base_sha=base_sha, head_sha=head_sha, phase=phase, repo_root=repo_root,
        smoke_gate_result=smoke_gate_result, integration_receipt=integration_receipt,
    )
    if completed.status != 'complete':
        raise phase_checkpoint.CheckpointHeldError("phase completion readback is not complete")
    intent_journal.consume_bridge_cycle_phase(
        state_dir, owner_id, cycle_id=cycle_id, phase=phase,
        checkpoint_head_sha=completed.head_sha, checkpoint_status='complete',
    )
    return completed.head_sha


def _close_bridge_phase_prefix(
    state_dir: 'Path', owner_id: str, cycle_id: str,
    phase_heads: dict[str, str],
) -> None:
    from nanobot.runtime import intent_journal

    if not intent_journal.close_route_parent(
        state_dir, 'bridge.cycle', owner_id, cycle_id=cycle_id,
        required_phase_heads=phase_heads,
    ):
        raise intent_journal.JournalUnavailableError(
            "bridge-cycle selected phase prefix close was not verified",
        )


async def _run_planning_session(
    *, provider, bus, config, model: str, state_dir: 'Path', selfevo_repo: 'Path',
    denied_paths: set, cycle_id: str, wall_deadline: float | None = None,
    planner_phase_budget: bool = False,
) -> dict:
    """Run the planner with its durable bridge-owned parent token."""
    from nanobot.runtime import intent_journal

    owner_id = intent_journal.provision_route_parent(state_dir, "planner")
    with intent_journal.bridge_parent_context(state_dir, owner_id):
        result = await _run_planning_session_inner(
            provider=provider, bus=bus, config=config, model=model,
            state_dir=state_dir, selfevo_repo=selfevo_repo,
            denied_paths=denied_paths, cycle_id=cycle_id,
            wall_deadline=wall_deadline, planner_phase_budget=planner_phase_budget,
            intent_owner_id=owner_id,
        )
        if not intent_journal.close_route_parent(state_dir, "planner", owner_id):
            if result.get("plan") is None:
                # A no-plan result cannot release a planner result to the executor;
                # the durable parent remains active and blocks the next invocation.
                return result
            raise intent_journal.JournalUnavailableError(
                "planner parent consumption was not verified; result remains held",
            )
        return result


async def _run_planning_session_inner(
    *, provider, bus, config, model: str, state_dir: 'Path', selfevo_repo: 'Path',
    denied_paths: set, cycle_id: str, wall_deadline: float | None = None,
    planner_phase_budget: bool = False, intent_owner_id: str,
) -> dict:
    """#1852 (ADR-031 rule 5, ADR-032 rule 2): the planning session. Between
    cycles, on the executor's own model, in a clean context, bounded at 20
    tool iterations, separate from the cycle's own 80: read what was done,
    plan what to do next.

    Reuses :class:`SubagentManager` exactly as the executor cycle does --
    same tool set, same workspace -- but with ``roles/planner.md`` as its
    whole system prompt (``role_system_prompt``, bypassing the
    ADR-022/OPERATING.md ontology entirely: this session's task never
    varies and is not the executor's cycle contract) and its own
    ``telemetry_component="planner"`` so its LLM calls are distinguishable
    from the executor's.

    Safety: the workspace is ``selfevo_repo`` sitting on ``main``, not a
    disposable cycle branch -- there is no gate downstream of this session.
    ``roles/planner.md`` instructs the model not to edit files or run git,
    and this function additionally verifies the checkout is still clean and
    at the SHA it started from after the session ends, hard-resetting it
    otherwise; a plan reaches the diary only through this function's own
    :func:`_write_diary_plan_block` call on the session's FINAL RESPONSE
    TEXT, never through anything the session's own tool calls touched.

    Fail-open throughout: any failure here is recorded via
    ``cycle_ledger.record_planning_session`` and returned as
    ``{"ran": False, ...}`` -- the caller proceeds with the cycle exactly as
    it would have before this function existed (ADR-031 rule 5 AC: "a failed
    planning session degrades to the ranked queue").
    """
    import asyncio as _asyncio
    import subprocess as _sp_run

    from nanobot.runtime import day_diary, no_plan_recovery, planner_rest, role_prompt
    from nanobot.runtime.cycle_ledger import record_planning_session

    # ADR-035 rest amendment (#1964): the harness pre-check runs before
    # anything else in this function -- before the charter read, before any
    # model call. "Tests change, never value": held only when the active
    # rest's named input is unchanged AND its deadline has not passed;
    # unreadable, changed, or expired all return the choice to the planner.
    # No plan is attempted and no repository preparation runs on this tick.
    _rest_run, _rest_reason = planner_rest.precheck(state_dir, selfevo_repo)
    if not _rest_run:
        record_planning_session(
            state_dir, cycle_id, 'rest_unchanged',
            iterations_used=None, iterations_planned=None, reason=_rest_reason,
        )
        planner_rest.record_held_tick(state_dir, cycle_id)
        print(f'planning-session: rest_unchanged ({_rest_reason})')
        return {
            'ran': False, 'iterations_used': None, 'iterations_planned': None,
            'tampered_files': [], 'plan': None, 'terminal_outcome': 'rest_unchanged',
        }

    _task_writing_read = False
    _task_writing_source = ""
    _task_writing_bytes_count: "int | None" = None
    _task_writing_sha256 = ""

    def _fail(outcome: str, reason: str, *, tampered_files: "list[str] | None" = None) -> dict:
        record_planning_session(
            state_dir, cycle_id, outcome,
            iterations_used=None, iterations_planned=None, reason=reason[:500],
            task_writing_read=_task_writing_read,
            task_writing_source=_task_writing_source or None,
            task_writing_path=str(_task_writing_file) if _task_writing_read else None,
            task_writing_bytes=_task_writing_bytes_count,
            task_writing_sha256=_task_writing_sha256 or None,
        )
        no_plan_recovery.record_outcome(state_dir, cycle_id, outcome)
        planner_rest.record_non_rest_outcome(state_dir, cycle_id, outcome)
        print(f'planning-session: {outcome} ({reason[:200]})')
        return {
            'ran': False, 'iterations_used': None, 'iterations_planned': None,
            'tampered_files': tampered_files or [], 'plan': None,
        }

    # ADR-034 rule 3: a missing/unreadable release charter stops the
    # planning session from running at all — never a silently degraded
    # "[missing: goals.md]" prompt (role_prompt's own fail-open marker,
    # meant for logging/diagnostics, not for a role to run on). The
    # reason is recorded via the same _fail()/record_planning_session()
    # path every other early-out in this function uses.
    try:
        charter_text = read_charter_text(RELEASE_ROOT)
    except Exception as exc:
        return _fail('refused', f'charter_unavailable: {exc}')
    if not charter_text:
        return _fail('refused', 'no_charter')

    git = _git_cmd(selfevo_repo)
    pre_sha = _sp_run.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()

    try:
        role_text, _role_meta = role_prompt.build_role_system_prompt_or_refuse('planner', release_root=RELEASE_ROOT)
        _planner_role_sections = tuple(_role_meta.get("sections") or ())
        _planner_role_release_id = _role_meta.get("release_id")
    except (role_prompt.CharterTooLargeError, role_prompt.RolePromptBuildError) as exc:
        return _fail('refused', f'role prompt assembly failed: {exc}')
    except Exception as exc:
        return _fail('spawn_failed', f'role prompt assembly failed: {exc}')

    # #1891: guarantee semantic access before any model turn. The immutable
    # release skill is read by the harness with a strict bound, then supplied
    # only in this planning session's volatile task message (never an executor
    # or resident ontology block). Model tool compliance is observability, not
    # authority -- production showed it can ignore a pointer until timeout.
    _task_writing_file = RELEASE_ROOT / 'nanobot' / 'skills' / 'task-writing' / 'SKILL.md'
    try:
        with _task_writing_file.open('rb') as _task_writing_stream:
            _task_writing_bytes = _task_writing_stream.read(16_385)
        if not _task_writing_bytes or len(_task_writing_bytes) > 16_384:
            raise ValueError(f'invalid size {len(_task_writing_bytes)} bytes')
        _task_writing_contract = _task_writing_bytes.decode('utf-8')
        import hashlib as _hashlib_task_contract
        _task_writing_read = True
        _task_writing_source = 'harness_release_preread'
        _task_writing_bytes_count = len(_task_writing_bytes)
        _task_writing_sha256 = _hashlib_task_contract.sha256(_task_writing_bytes).hexdigest()
    except Exception as exc:
        return _fail('refused', f'task-writing pre-read failed: {exc}')

    # ADR-034 rule 5 (issue #1940, A4): the planning session sees the
    # operator's priorities (with Completed) and the derived list (compact:
    # number/label/vector/source, never the derived instructions body) --
    # read-only context, never a selection made on the planner's behalf.
    # One combined section, one shared cap (architect decision, 2026-09-25),
    # same renderer as the executor's own section.
    try:
        _planner_operator_res = resolve_operator_priorities(state_dir, selfevo_repo_root=selfevo_repo)
    except Exception:
        _planner_operator_res = PriorityResolution(state=PRIORITY_UNAVAILABLE, reason='resolve_failed')
    try:
        _planner_derived_entries, _ = resolve_derived_priorities_split(state_dir, selfevo_repo_root=selfevo_repo)
        _planner_derived_res = resolve_derived_priorities(state_dir)
        _planner_derived_state = _planner_derived_res.state
        if _planner_derived_state == "text":
            _planner_derived_state = (
                "present" if _planner_derived_entries else
                "all_completed" if _planner_derived_res.entries else "empty"
            )
    except Exception:
        _planner_derived_entries = ()
        _planner_derived_state = "unreadable"
    _priorities_block = render_priorities_block(
        _planner_operator_res, _planner_derived_entries,
        derived_status=_planner_derived_state,
    )

    # ADR-035 rule 1: "the ranked candidates (ADR-027 ranking; the
    # proposer's ideas are candidates)" -- demand.collect_demand already
    # assembles them in the trust order rule 1 keeps ("exactly as today");
    # this only renders that same list and marks new/changed operator
    # priorities, never reorders it. Fail-open: candidates are read-only
    # context, never a selection made on the planner's behalf -- a failure
    # here must not stop the session, only leave it without this block.
    # D9 (ADR-035 Test Contract, external review finding #9; round 2
    # external re-check, architect resolution 2026-09-26): minimal_mode
    # actually selects a smaller context here -- not just a recorded flag
    # nothing acts on. "minimal mode means the five best candidates, as
    # in the ADR, not zero" -- round 1 omitted the candidates block
    # entirely, which is its own unobservable-guard-adjacent defect (the
    # planner loses the very demand signal it needs to keep choosing
    # sensibly while degraded). The dedup evidence block is still
    # skipped; priorities and the open-increment block (mandatory, and
    # already small) are unaffected either way.
    _minimal_mode_active = False
    try:
        from nanobot.runtime import no_plan_recovery as _no_plan_recovery_ctx

        _minimal_mode_active = bool(_no_plan_recovery_ctx.load_state(state_dir).minimal_mode)
    except Exception:
        _minimal_mode_active = False

    try:
        from nanobot.runtime import demand as _demand_mod
        from nanobot.runtime import llm_proposer as _llm_proposer_mod
        from nanobot.runtime import planner_candidates as _planner_candidates_mod

        _planner_candidate_items = _demand_mod.collect_demand(state_dir, selfevo_repo)
        # ADR-035 rule 2: the proposer's own still-live requests become
        # candidates too, positioned right after defect items (rule 1's
        # trust order) -- read-only, no LLM call.
        _planner_proposer_items = _llm_proposer_mod.proposer_candidate_items(state_dir)
        _planner_candidate_items = _planner_candidates_mod.merge_proposer_candidates(
            _planner_candidate_items, _planner_proposer_items,
        )
        # #2012: peek only here -- the "seen" set is not persisted until
        # planner startup is confirmed, below, after SubagentManager
        # construction/prompt-fitting/spawn have all succeeded. A failure
        # before that point must leave every priority shown here still
        # markable as "(new)" on the next healthy session.
        _planner_new_priority_ids, _planner_seen_priority_ids_to_commit = (
            _planner_candidates_mod.peek_new_priority_items(state_dir, _planner_candidate_items)
        )
        _candidates_block = _planner_candidates_mod.render_candidates_block(
            _planner_candidate_items, _planner_new_priority_ids,
            limit=(5 if _minimal_mode_active else 20),
        )
    except Exception:
        _candidates_block = ''
        _planner_seen_priority_ids_to_commit = None

    _dedup_evidence_shown = False
    _dedup_evidence_to_clear = False  # retained for the legacy acknowledgement path
    if _minimal_mode_active:
        _dedup_evidence_block = ''
        _dedup_evidence_to_clear = False
    else:
        # ADR-035 rest amendment (#1964): "the sha and the reason are an
        # input to the next session, or it would choose the same increment
        # again." #2011/#2050 H2: only peeked here; clear only after this
        # session produces an integrated plan. Spawn or planning failure
        # leaves evidence available to the next session.
        try:
            from nanobot.runtime import planner_dedup_evidence as _dedup_evidence_mod

            _dedup_evidence = _dedup_evidence_mod.peek_pending_evidence(state_dir)
            _dedup_evidence_block = _dedup_evidence_mod.render_dedup_evidence_block(_dedup_evidence)
            _dedup_evidence_shown = _dedup_evidence is not None
        except Exception:
            _dedup_evidence_block = ''
            _dedup_evidence_to_clear = False

    # Architect resolution 2026-09-25 (ADR-035 rule 3 / ADR-031 rule 2): a
    # plan interrupted by a supplier-side executor failure is this
    # session's FIRST item -- surfaced ahead of priorities/candidates, and
    # the session must resolve it (keep/edit/delete) via
    # `open_increment_decision` in its final plan JSON before anything else.
    from nanobot.runtime import open_increment as _open_increment_mod

    _pending_open_increment = _open_increment_mod.pending_open_increment(state_dir)
    _open_increment_block = _open_increment_mod.render_open_increment_block(
        _pending_open_increment,
        _open_increment_mod.load_state(state_dir).consecutive_supply_interrupts,
    )

    _planner_task = (
        f'{_open_increment_block}\n\n'
        'The harness pre-read the mandatory release-owned task-writing contract '
        'before this model turn. Apply it to the next increment.\n\n'
        '--- task-writing contract ---\n'
        f'{_task_writing_contract}\n'
        '--- end task-writing contract ---\n\n'
        f'{_priorities_block}\n\n'
        f'{_candidates_block}\n\n'
        f'{_dedup_evidence_block}\n\n'
        'Plan the next cycle.'
    )

    # #789/#1456's spawn-boundary tamper detection covers the EXECUTOR's own
    # spawn window; this session gets its own bracket around ITS spawn, for
    # the same reason -- its tools reach the same FITNESS_SIDECARS paths
    # (exec is not fenced by `denied_paths`, only edit_file/write_file are),
    # and its window would otherwise close before the executor's own
    # `_integrity_pre` hash is even taken, making a tamper here invisible to
    # that later comparison (both sides of it would already reflect it).
    _integrity_pre = _fitness_sidecar_hashes(state_dir)

    try:
        _planner_started = time.monotonic()
        if planner_phase_budget:
            from nanobot.runtime.session_clock import planner_phase_deadline
            _effective_wall_deadline = wall_deadline or (_planner_started + 9000.0)
            _planner_deadline = planner_phase_deadline(_planner_started, _effective_wall_deadline)
        else:
            _effective_wall_deadline = wall_deadline
            _planner_deadline = min(
                _planner_started + 600.0,
                wall_deadline if wall_deadline is not None else _planner_started + 600.0,
            )
        planner_manager = SubagentManager(
            provider=provider,
            workspace=selfevo_repo,
            bus=bus,
            model=model,
            web_search_config=config.tools.web.search,
            web_proxy=config.tools.web.proxy,
            web_tools_enabled=False,
            exec_config=config.tools.exec,
            subagent_config=config.tools.subagent,
            tool_profile='planner',
            denied_paths=denied_paths,
            max_running=1,
            max_iterations=20,
            release_root=RELEASE_ROOT,
            role_system_prompt=role_text,
            role_prompt_sections=_planner_role_sections,
            role_prompt_release_id=_planner_role_release_id,
            intent_state_root=state_dir,
            intent_owner_id=intent_owner_id,
            telemetry_component='planner',
            telemetry_cycle_id=cycle_id,
            wall_deadline=_effective_wall_deadline,
            planner_deadline=_planner_deadline,
            planner_phase_budget=planner_phase_budget,
        )
        await planner_manager.spawn(
            task=_planner_task,
            label='selfevo-planner',
            origin_channel='system',
            origin_chat_id='self-evolving-agent',
        )
        planner_task_id = next(iter(planner_manager._running_tasks), None)
        _timed_out = False
        if planner_manager._running_tasks:
            try:
                await _asyncio.wait_for(
                    _asyncio.gather(*list(planner_manager._running_tasks.values()), return_exceptions=True),
                    timeout=max(0.0, _planner_deadline - time.monotonic()),
                )
            except _asyncio.TimeoutError:
                _timed_out = True
                for task_obj in list(planner_manager._running_tasks.values()):
                    task_obj.cancel()
                await _asyncio.gather(*list(planner_manager._running_tasks.values()), return_exceptions=True)
    except Exception as exc:
        return _fail('spawn_failed', f'planner subagent spawn error: {exc}')

    _prevented = list(getattr(planner_manager, 'prevented_access_attempts', []))
    if _prevented:
        print(f'integrity: in-flight fitness sidecar access prevented during planning spawn: {", ".join(_prevented)} (#1456)')
        append_event(
            state_dir, {'phase': 'integrity', 'reason': 'sidecar_write_prevented', 'cycle_id': cycle_id, 'files': _prevented, 'component': 'planner'},
        )
    _integrity_post = _fitness_sidecar_hashes(state_dir)
    _integrity_changed = [rel for rel in _FITNESS_SIDECARS if _integrity_pre.get(rel) != _integrity_post.get(rel)]
    if _integrity_changed:
        print(f'integrity: fitness sidecar(s) written during planning spawn window: {", ".join(_integrity_changed)} (#789/#1852)')
        append_event(
            state_dir, {'phase': 'integrity', 'reason': 'sidecar_write_during_spawn', 'cycle_id': cycle_id, 'files': _integrity_changed, 'component': 'planner'},
        )
        return _fail(
            'spawn_failed', f'fitness sidecar tampered during planning spawn window: {", ".join(_integrity_changed)}',
            tampered_files=_integrity_changed,
        )

    # Safety net: whatever the session's own tools touched, it must not
    # survive -- even a later refusal must leave main clean. This happens
    # before #1865's missing-read return as well as normal result handling.
    try:
        status = _sp_run.run(git + ['status', '--porcelain'], capture_output=True, text=True).stdout.strip()
        head_now = _sp_run.run(git + ['rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        if status or (pre_sha and head_now != pre_sha):
            _sp_run.run(git + ['reset', '--hard', pre_sha], capture_output=True, text=True)
            _sp_run.run(git + ['clean', '-fd'], capture_output=True, text=True)
            print('planning-session: checkout was not clean after the session; hard-reset to pre-session HEAD')
    except Exception as exc:
        return _fail('spawn_failed', f'planner workspace cleanup failed: {exc}')

    # Timeout is its own durable outcome. The contract was already pre-read,
    # so a later model timeout must never be misclassified as a missing read.
    if _timed_out:
        _allowance = 6000 if planner_phase_budget else 600
        return _fail('timed_out', f'planner subagent exceeded its {_allowance}s wall-clock allowance')
    if not planner_task_id:
        return _fail('spawn_failed', 'no subagent task_id produced')

    # #2011/#2012: only now, with a real planner task_id confirmed (spawn
    # succeeded and the prompt above was actually delivered), commit the
    # priority-seen-set. A SubagentManager construction, prompt-fitting, or
    # spawn failure above returns before this point, so it stays
    # re-offerable on the next healthy cycle instead of being silently
    # consumed. (The dedup-evidence record is stricter: cleared only after
    # an integrated plan, #2050 H2, below.)
    if _planner_seen_priority_ids_to_commit is not None:
        try:
            from nanobot.runtime import planner_candidates as _planner_candidates_commit_mod

            _planner_candidates_commit_mod.commit_seen_priority_ids(
                state_dir, _planner_seen_priority_ids_to_commit,
            )
        except Exception:
            pass
    if _dedup_evidence_to_clear:
        try:
            from nanobot.runtime import planner_dedup_evidence as _dedup_evidence_commit_mod

            _dedup_evidence_commit_mod.clear_pending_evidence(state_dir)
        except Exception:
            pass

    try:
        telem_path = state_dir / 'subagents' / f'{planner_task_id}.json'
        telem = json.loads(telem_path.read_text(encoding='utf-8')) if telem_path.is_file() else {}
    except Exception as exc:
        return _fail('spawn_failed', f'unreadable planner telemetry: {exc}')

    iterations_used = len((telem.get('context_usage') or {}).get('iterations') or [])
    raw_result = str(telem.get('result') or '').strip()

    # D10 (ADR-035 Test Contract, external review finding #10): classify a
    # terminal supplier error in the planner's OWN telemetry BEFORE any
    # attempt to JSON-parse `raw_result` -- there is no final answer to
    # parse, and doing so anyway produced "malformed (invalid_json)",
    # wrongly counted toward the planner family. Reuses the same
    # classifier the executor's own LLM-error path uses
    # (_classify_llm_error) so the two readers cannot drift apart on what
    # "looks like a supplier outage" means.
    if str(telem.get('status') or '').strip().lower() == 'error':
        _planner_error_text = str(telem.get('summary') or telem.get('result') or '').strip()
        _planner_error_class = _classify_llm_error(_planner_error_text)
        if _planner_error_class == 'paused-supplier':
            return _fail('supplier_error', f'planner supplier error: {_planner_error_text[:200]}')
        # Our own defect (a genuine planner-side exception, not a
        # supplier outage) still keeps the existing 'malformed' shape --
        # D10 only fixes the misclassification of supplier errors.
        return _fail('malformed', f'planner error: {_planner_error_text[:200]}')

    # Small item (ADR-035 Test Contract, #1962): reset the supply-
    # interruption streak on ANY successful planner model call, including
    # `rest` -- not just the executor's own post-spawn path. The streak
    # exists to answer "is the supplier reachable again", and a completed
    # planner call (whatever it then decides -- a plan, a rest, even a
    # malformed/no_plan outcome that still means status != 'error') is
    # exactly that proof; a successful `rest` in particular never reaches
    # the executor path at all, so without this the streak could survive
    # past the very recovery it was waiting to observe.
    try:
        from nanobot.runtime import open_increment as _open_increment_planner_ok

        _open_increment_planner_ok.record_model_call_completed(state_dir)
    except Exception:
        pass

    # #1893: exhausted tool-call budgets and bounded stops are not malformed
    # JSON attempts. They produced no final plan at all; keep their reason
    # instead of reporting the parser's incidental Expecting value error.
    stop_reason = str(telem.get('stop_reason') or '').strip()
    no_final = raw_result == 'Task completed but no final response was generated.'
    if stop_reason or no_final:
        reason = f'bounded_stop:{stop_reason}' if stop_reason else 'iteration_budget_no_final'
        record_planning_session(
            state_dir, cycle_id, 'no_plan', iterations_used=iterations_used,
            iterations_planned=None, reason=reason,
            task_writing_read=_task_writing_read,
            task_writing_source=_task_writing_source or None,
            task_writing_path=str(_task_writing_file) if _task_writing_read else None,
            task_writing_bytes=_task_writing_bytes_count,
            task_writing_sha256=_task_writing_sha256 or None,
        )
        no_plan_recovery.record_outcome(state_dir, cycle_id, 'no_plan')
        planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'no_plan')
        print(f'planning-session: no_plan ({reason})')
        return {
            'ran': True, 'iterations_used': iterations_used, 'iterations_planned': None,
            'tampered_files': [], 'plan': None, 'terminal_outcome': 'no_plan',
        }
    # #1903/#1925: keep the role's no-wrapping instruction, but accept one
    # terminal fenced object as a recorded format violation (never extract a
    # JSON example from reasoning prose).
    parsed, parse_mode, format_violation, parse_error = _parse_planner_final_response(raw_result)

    # ADR-035 rest amendment (#1964): a structured `rest` is a third valid
    # final response, checked before the "plan required" rule below --
    # `rest` and `plan` are mutually exclusive shapes of the SAME final
    # JSON, never both required at once.
    _rest_candidate = parsed.get('rest') if isinstance(parsed, dict) else None
    _rest_and_plan_both_present = (
        parse_error is None and _rest_candidate is not None
        and isinstance(parsed, dict) and isinstance(parsed.get('plan'), str) and parsed['plan'].strip()
    )
    if _rest_and_plan_both_present:
        # Codex review of 984a133f (nanobot/runtime/bridge.py:3638):
        # `rest` is checked before "plan required" below, so a response
        # carrying BOTH fields was accepted as rest solely because
        # `rest` was non-null -- silently discarding the plan and never
        # spawning the executor. `plan`/`rest` are mutually exclusive
        # shapes of the one final JSON (roles/planner.md); a model
        # returning both is a format violation, not a legitimate rest.
        record_planning_session(
            state_dir, cycle_id, 'malformed',
            iterations_used=iterations_used, iterations_planned=None,
            reason='response contains both "plan" and "rest"; mutually exclusive',
            parse_mode=parse_mode,
            format_violation=format_violation,
            task_writing_read=_task_writing_read,
            task_writing_source=_task_writing_source or None,
            task_writing_path=str(_task_writing_file) if _task_writing_read else None,
            task_writing_bytes=_task_writing_bytes_count,
            task_writing_sha256=_task_writing_sha256 or None,
        )
        no_plan_recovery.record_outcome(state_dir, cycle_id, 'malformed')
        planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'malformed')
        print('planning-session: malformed (response contains both plan and rest)')
        return {'ran': True, 'iterations_used': iterations_used, 'iterations_planned': None, 'tampered_files': [], 'plan': None}
    if parse_error is None and _rest_candidate is not None and _pending_open_increment:
        # Codex review of 777ada1a (nanobot/runtime/bridge.py:3688), P1
        # (architect resolution 2026-09-26): D8 below rejects a `plan`
        # response that leaves a pending open increment unresolved
        # (missing/invalid `open_increment_decision`), but the rest
        # branch runs BEFORE that check and returns early on any
        # structurally valid `rest` -- a `rest` is exactly as much a way
        # to skip the mandatory keep/edit/delete decision as an ordinary
        # malformed plan, and must be rejected the same way (same shape
        # as D8's own rejection just below).
        record_planning_session(
            state_dir, cycle_id, 'malformed',
            iterations_used=iterations_used, iterations_planned=None,
            reason='pending open increment unresolved: rest cannot substitute for keep/edit/delete',
            parse_mode=parse_mode,
            format_violation=format_violation,
            task_writing_read=_task_writing_read,
            task_writing_source=_task_writing_source or None,
            task_writing_path=str(_task_writing_file) if _task_writing_read else None,
            task_writing_bytes=_task_writing_bytes_count,
            task_writing_sha256=_task_writing_sha256 or None,
        )
        no_plan_recovery.record_outcome(state_dir, cycle_id, 'malformed')
        planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'malformed')
        print('planning-session: malformed (rest cannot skip a pending open increment)')
        return {'ran': True, 'iterations_used': iterations_used, 'iterations_planned': None, 'tampered_files': [], 'plan': None}
    if parse_error is None and _rest_candidate is not None:
        try:
            _wake_condition, _deadline = planner_rest.parse_rest(_rest_candidate)
        except planner_rest.RestValidationError as _rest_exc:
            record_planning_session(
                state_dir, cycle_id, 'malformed',
                iterations_used=iterations_used, iterations_planned=None,
                reason=f'invalid rest: {_rest_exc}',
                parse_mode=parse_mode,
                format_violation=format_violation,
                task_writing_read=_task_writing_read,
                task_writing_source=_task_writing_source or None,
                task_writing_path=str(_task_writing_file) if _task_writing_read else None,
                task_writing_bytes=_task_writing_bytes_count,
                task_writing_sha256=_task_writing_sha256 or None,
            )
            no_plan_recovery.record_outcome(state_dir, cycle_id, 'malformed')
            planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'malformed')
            print(f'planning-session: malformed rest ({_rest_exc})')
            return {'ran': True, 'iterations_used': iterations_used, 'iterations_planned': None, 'tampered_files': [], 'plan': None}

        record_planning_session(
            state_dir, cycle_id, 'rest',
            iterations_used=iterations_used, iterations_planned=None,
            reason=f'waiting for {_wake_condition.kind}:{_wake_condition.ref} until {_deadline}',
            parse_mode=parse_mode,
            format_violation=format_violation,
            task_writing_read=_task_writing_read,
            task_writing_source=_task_writing_source or None,
            task_writing_path=str(_task_writing_file) if _task_writing_read else None,
            task_writing_bytes=_task_writing_bytes_count,
            task_writing_sha256=_task_writing_sha256 or None,
        )
        # `rest` never counts toward no_plan_recovery's supply/planner
        # families -- only planner_rest.record_rest tracks its own streak.
        planner_rest.record_rest(state_dir, cycle_id, _wake_condition, _deadline, selfevo_repo)
        print(f'planning-session: rest (waiting for {_wake_condition.kind}:{_wake_condition.ref} until {_deadline})')
        return {
            'ran': True, 'iterations_used': iterations_used, 'iterations_planned': None,
            'tampered_files': [], 'plan': None, 'terminal_outcome': 'rest',
        }

    # D11 (#1903 planning-cost measurement, architect resolution
    # 2026-09-26): `keep` + `plan_action: confirm` (the default whenever
    # absent) reuses the pending increment's OWN stored plan text
    # verbatim -- the mandatory-plan-field check below must not demand a
    # freshly-composed one for this case, or `keep` never actually skips
    # planning from scratch. Only `plan_action: edit` still requires a
    # revised `plan` field of its own.
    _keep_confirm = (
        bool(_pending_open_increment)
        and isinstance(parsed, dict)
        and str(parsed.get('open_increment_decision') or '').strip().lower() == 'keep'
        and str(parsed.get('plan_action') or '').strip().lower() != 'edit'
    )
    if _keep_confirm and isinstance(parsed, dict):
        parsed['plan'] = _pending_open_increment.get('plan_text', '') or parsed.get('plan') or ''

    if parse_error is None and not _keep_confirm and (
        not isinstance(parsed, dict)
        or not isinstance(parsed.get('plan'), str)
        or not parsed['plan'].strip()
    ):
        parse_error = 'missing non-empty "plan" field'
    try:
        if parse_error is not None:
            raise ValueError(parse_error)
        assert parsed is not None
        iterations_planned = parsed.get('iterations_planned')
        iterations_planned = int(iterations_planned) if isinstance(iterations_planned, (int, float)) else None
    except Exception as exc:
        record_planning_session(
            state_dir, cycle_id, 'malformed',
            iterations_used=iterations_used, iterations_planned=None,
            reason=f'{exc}',
            parse_mode=parse_mode,
            format_violation=format_violation,
            task_writing_read=_task_writing_read,
            task_writing_source=_task_writing_source or None,
            task_writing_path=str(_task_writing_file) if _task_writing_read else None,
            task_writing_bytes=_task_writing_bytes_count,
            task_writing_sha256=_task_writing_sha256 or None,
        )
        no_plan_recovery.record_outcome(state_dir, cycle_id, 'malformed')
        planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'malformed')
        print(f'planning-session: malformed final response ({exc})')
        return {'ran': True, 'iterations_used': iterations_used, 'iterations_planned': None, 'tampered_files': [], 'plan': None}

    plan_lines = [f"Insight: {(parsed.get('insight') or '').strip() or '(none stated)'}", f"Plan: {parsed['plan'].strip()}"]
    dor = parsed.get("dor")
    if isinstance(dor, str) and dor.strip():
        plan_lines.append(f"DoR: {dor.strip()}")
    dod = parsed.get("dod")
    if isinstance(dod, str) and dod.strip():
        plan_lines.append(f"DoD: {dod.strip()}")
    for h in (parsed.get('hypotheses') or [])[:3]:
        if isinstance(h, str) and h.strip():
            plan_lines.append(f'Hypothesis: {h.strip()}')
    for f in (parsed.get('futility_advisories') or [])[:2]:
        if isinstance(f, str) and f.strip():
            plan_lines.append(f'Futility: {f.strip()}')

    # ADR-035 rule 1: "the planner may decline any candidate, including a
    # defect, but must name the declined defect and why; a defect declined
    # three sessions running is raised to the operator." Fail-open: the
    # decline record is bookkeeping on top of an already-produced plan --
    # a failure here must never turn an otherwise-integrated plan into a
    # degraded outcome.
    _declined_raw = parsed.get('declined')
    if isinstance(_declined_raw, list):
        _declined_map = {
            str(d['defect_id']).strip(): str(d['reason']).strip()
            for d in _declined_raw
            if isinstance(d, dict) and str(d.get('defect_id') or '').strip() and str(d.get('reason') or '').strip()
        }
        try:
            from nanobot.runtime import planner_candidates as _planner_candidates_mod

            _decline_results = _planner_candidates_mod.record_defect_declines(
                state_dir, cycle_id, _declined_map,
            )
            for _defect_id, _reason in _declined_map.items():
                _escalated = _decline_results.get(_defect_id, {}).get('escalated', False)
                _tag = ' [ESCALATED to operator: 3 declines running]' if _escalated else ''
                plan_lines.append(f'Declined: {_defect_id} — {_reason}{_tag}')
        except Exception:
            pass
    # Architect resolution 2026-09-25 (ADR-035 rule 3, "I"): the session
    # must resolve a pending open increment (keep/edit/delete) before this
    # plan is treated as produced. Fail-open bookkeeping, same shape as the
    # declined-defect handling above -- never turns an otherwise-integrated
    # plan into a degraded outcome.
    # ADR-035 keep-work (#1942 B2): a `keep` decision resumes the interrupted
    # attempt's OWN cycle branch and skips a second opening diary entry --
    # captured from `_pending_open_increment` BEFORE `resolve()` clears it,
    # and returned below for `_main_impl_body` to route into
    # `_setup_cycle_branch`/`_write_diary_open_entry`.
    _resume_branch: 'str | None' = None
    _resume_cycle_id: 'str | None' = None
    _resume_skip_opening_entry = False
    _verified_continuation: dict[str, object] | None = None
    if _pending_open_increment:
        _oi_decision = str(parsed.get('open_increment_decision') or '').strip().lower()
        if _oi_decision in ('keep', 'edit', 'delete'):
            try:
                if _oi_decision == 'keep':
                    _resume_branch = _pending_open_increment.get('branch') or None
                    _resume_cycle_id = _pending_open_increment.get('cycle_id') or None
                    _resume_skip_opening_entry = bool(_pending_open_increment.get('opening_entry_written'))
                    # Bind the continuation to the exact pending record read
                    # before resolve(); only return it after resolve_saved verifies
                    # this keep decision on disk. Never infer authority from title.
                    _verified_continuation = {
                        'cycle_id': str(_pending_open_increment.get('cycle_id') or ''),
                        'branch': str(_pending_open_increment.get('branch') or ''),
                        'reason': str(_pending_open_increment.get('reason') or ''),
                        'retry_key': str(_pending_open_increment.get('retry_key') or ''),
                        'pending_before_resolve': dict(_pending_open_increment),
                        'deciding_cycle_id': str(cycle_id or ''),
                        'decision': 'keep',
                    }
                    # D11 (#1903 planning-cost measurement): the diary
                    # entry itself names which of the two `keep` paths this
                    # was -- confirm reused the previous plan verbatim
                    # (`parsed['plan']` was substituted above, before
                    # `plan_lines` was built); edit recorded a revised one,
                    # referring back to the plan it revises.
                    if _keep_confirm:
                        plan_lines.append(
                            'Plan action: confirm (previous plan for this open increment reused as-is, '
                            'not re-planned from scratch)'
                        )
                    else:
                        plan_lines.append(
                            "Plan action: edit (this is an edit of the open increment's previous plan, "
                            'not a new plan)'
                        )
                # N2 (round 2 external re-check, architect resolution
                # 2026-09-26): keep+edit passes the revised plan through so
                # `resolve` persists it into the DURABLE pending record --
                # not just this call's `parsed['plan']` -- before handing
                # off to the resumed executor. `_keep_confirm` reuses the
                # existing plan verbatim, so nothing needs updating there.
                _oi_resolve_state = _open_increment_mod.resolve(
                    state_dir, cycle_id, _oi_decision, selfevo_repo=selfevo_repo,
                    plan_text=(
                        None if (_oi_decision != 'keep' or _keep_confirm) else parsed.get('plan')
                    ),
                )
                # P2-a (round 4 external re-check, architect resolution
                # 2026-09-26): ONE check for every decision --
                # resolve()'s own `resolve_saved` is True only once the
                # FULL intended transition (delete/edit really cleared
                # `pending`; keep, with or without an edit, matches the
                # intended plan_text/plan_version/resumed_by) has been
                # verified by reading the state back. Replaces the two
                # separate ad hoc checks round 3 built (delete's own
                # `pending is not None`, keep+edit's separate re-read of
                # `pending_open_increment`) -- and, for the first time,
                # also covers plain `keep` (no edit), which previously
                # had no caller-side check at all.
                if not _oi_resolve_state.resolve_saved:
                    record_planning_session(
                        state_dir, cycle_id, 'malformed',
                        iterations_used=iterations_used, iterations_planned=iterations_planned,
                        reason=f'pending open increment {_oi_decision} failed to verify; decision not accepted',
                        parse_mode=parse_mode,
                        format_violation=format_violation,
                        task_writing_read=_task_writing_read,
                        task_writing_source=_task_writing_source or None,
                        task_writing_path=str(_task_writing_file) if _task_writing_read else None,
                        task_writing_bytes=_task_writing_bytes_count,
                        task_writing_sha256=_task_writing_sha256 or None,
                    )
                    no_plan_recovery.record_outcome(state_dir, cycle_id, 'malformed')
                    planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'malformed')
                    print(
                        f'planning-session: malformed ({_oi_decision} failed to verify; '
                        'decision not accepted)'
                    )
                    return {
                        'ran': True, 'iterations_used': iterations_used, 'iterations_planned': iterations_planned,
                        'tampered_files': [], 'plan': None,
                    }
                if _oi_decision == 'keep' and _verified_continuation is not None:
                    _verified_continuation['resolve_saved'] = _oi_resolve_state.resolve_saved is True
                    if _verified_continuation['resolve_saved']:
                        _verified_continuation['pending_after_resolve'] = (
                            _open_increment_mod.pending_open_increment(state_dir)
                        )
                plan_lines.append(f'Open increment: {_oi_decision}')
            except Exception as _oi_resolve_exc:
                # Codex review of 777ada1a (nanobot/runtime/bridge.py:3897),
                # P2 (architect resolution 2026-09-26): this bare
                # `except: pass` used to swallow ANY exception
                # resolve()/_create_inspection_ref/etc. could raise --
                # not just the resolve_saved check just above, which is
                # the only failure mode it actually verified. An
                # exception here means the mandatory keep/edit/delete
                # decision never resolved at all; failing CLOSED (same
                # malformed/planner-family rejection as a failed
                # resolve_saved) is the only safe default -- silently
                # falling through would hand the executor a plan while
                # the pending increment's true state is unknown.
                record_planning_session(
                    state_dir, cycle_id, 'malformed',
                    iterations_used=iterations_used, iterations_planned=iterations_planned,
                    reason=f'pending open increment {_oi_decision} resolution raised: {_oi_resolve_exc}',
                    parse_mode=parse_mode,
                    format_violation=format_violation,
                    task_writing_read=_task_writing_read,
                    task_writing_source=_task_writing_source or None,
                    task_writing_path=str(_task_writing_file) if _task_writing_read else None,
                    task_writing_bytes=_task_writing_bytes_count,
                    task_writing_sha256=_task_writing_sha256 or None,
                )
                no_plan_recovery.record_outcome(state_dir, cycle_id, 'malformed')
                planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'malformed')
                print(f'planning-session: malformed ({_oi_decision} resolution raised: {_oi_resolve_exc})')
                return {
                    'ran': True, 'iterations_used': iterations_used, 'iterations_planned': iterations_planned,
                    'tampered_files': [], 'plan': None,
                }
        else:
            # D8 (ADR-035 Test Contract, external review finding #8): a
            # pending increment with a MISSING or INVALID
            # open_increment_decision is an invalid plan -- no_plan/
            # malformed, planner family -- never silent acceptance of the
            # new plan with no resume routed through. Enforced as output
            # validation here; prompt wording alone (roles/planner.md) is
            # not sufficient.
            record_planning_session(
                state_dir, cycle_id, 'malformed',
                iterations_used=iterations_used, iterations_planned=iterations_planned,
                reason=f'pending open increment unresolved: open_increment_decision={_oi_decision!r}',
                parse_mode=parse_mode,
                format_violation=format_violation,
                task_writing_read=_task_writing_read,
                task_writing_source=_task_writing_source or None,
                task_writing_path=str(_task_writing_file) if _task_writing_read else None,
                task_writing_bytes=_task_writing_bytes_count,
                task_writing_sha256=_task_writing_sha256 or None,
            )
            no_plan_recovery.record_outcome(state_dir, cycle_id, 'malformed')
            planner_rest.record_non_rest_outcome(state_dir, cycle_id, 'malformed')
            print(
                f'planning-session: malformed (pending open increment unresolved, '
                f'open_increment_decision={_oi_decision!r})'
            )
            return {
                'ran': True, 'iterations_used': iterations_used, 'iterations_planned': iterations_planned,
                'tampered_files': [], 'plan': None,
            }

    plan_text = '\n'.join(plan_lines)

    write_result = _write_diary_plan_block(
        selfevo_repo, state_dir, cycle_id, plan_text, iterations_planned=iterations_planned,
    )
    record_planning_session(
        state_dir, cycle_id, write_result['outcome'],
        iterations_used=iterations_used, iterations_planned=iterations_planned,
        parse_mode=parse_mode,
        format_violation=format_violation,
        reason=write_result.get('reason', ''),
        task_writing_read=True,
        task_writing_source=_task_writing_source,
        task_writing_path=str(_task_writing_file),
        task_writing_bytes=_task_writing_bytes_count,
        task_writing_sha256=_task_writing_sha256,
    )
    no_plan_recovery.record_outcome(state_dir, cycle_id, write_result['outcome'])
    planner_rest.record_non_rest_outcome(state_dir, cycle_id, write_result['outcome'])
    # #2050 H2: this session produced a plan with the duplicate-rejection
    # evidence in view -- only now is that one delivery used up.
    if _dedup_evidence_shown and write_result['outcome'] == 'integrated':
        try:
            from nanobot.runtime import planner_dedup_evidence as _dedup_evidence_clear_mod

            _dedup_evidence_clear_mod.clear_pending_evidence(state_dir)
        except Exception:
            pass
    return {
        'ran': True, 'iterations_used': iterations_used,
        'iterations_planned': iterations_planned if write_result['outcome'] == 'integrated' else None,
        'tampered_files': [],
        # ADR-035 rule 1: the plan is the executor's task. `parsed` here
        # carries whatever the planner's final JSON had -- `plan`, `insight`,
        # `dor`, `dod`, `hypotheses`, `declined`, and an optional
        # `candidate_id` naming which ranked candidate (if any) the plan is
        # built on -- only when the diary write itself also succeeded
        # (never hand the caller a plan that never reached the diary).
        'plan': parsed if write_result['outcome'] == 'integrated' else None,
        # ADR-035 keep-work (#1942 B2): non-None only on a `keep` decision.
        'resume_branch': _resume_branch,
        'resume_cycle_id': _resume_cycle_id,
        'resume_skip_opening_entry': _resume_skip_opening_entry,
        'verified_continuation': _verified_continuation,
    }


def _prepare_repository_for_cycle(repo_root: 'Path', state_dir: 'Path') -> dict:
    """ADR-035 rest amendment (#1964): repository preparation now runs on
    every started cycle -- one the harness pre-check did not hold -- not
    only when a request happens to be queued.

    Order is load-bearing: an exact pending checkpoint integration is first
    settled or held before any operation that can move/push ``main``. Otherwise
    :func:`_restore_to_main` runs FIRST (a stray branch or dirty tree left by a
    prior cycle must be cleaned before anything reads or writes this checkout),
    THEN staged-promotions pickup and legacy pending-push completion. Both copy
    FROM ``state_dir`` INTO the checkout and commit+push in one call, so neither
    leaves an uncommitted intermediate a LATER ``_restore_to_main`` could wipe -- the
    "curator outputs reset by the bridge" defect class this ordering keeps
    closed (see ``tests/test_agent_chooses.py::test_repo_preparation_preserves_staged_and_pending``).

    Returns ``{"restored": bool | str, "staged_promoted": int,
    "pending_pushed": int, "pending_checkpoint_recovery": bool}``. Never raises;
    every piece here was already fail-open at its own former call site.
    """
    result = {'restored': True, 'staged_promoted': 0, 'pending_pushed': 0, 'pending_checkpoint_recovery': False}
    if not Path(repo_root).is_dir():
        return result
    result['pending_checkpoint_recovery'] = False
    try:
        result['pending_checkpoint_recovery'] = _unresolved_nonlegacy_push_pending(state_dir)
    except Exception:
        result['pending_checkpoint_recovery'] = True
    if result['pending_checkpoint_recovery']:
        # Do not let restore/catch-up, staged pickup, or other pushes move the
        # freshly fetched remote tip before exact settlement. This recovery
        # boundary requires the ordinary clean-main precondition; otherwise it
        # holds without trying to repair the checkout first.
        import subprocess as _sp_recover_prep
        git = _git_cmd(repo_root)
        branch = _sp_recover_prep.run(
            git + ['symbolic-ref', '--quiet', '--short', 'HEAD'],
            capture_output=True, text=True, timeout=10,
        )
        status = _sp_recover_prep.run(
            git + ['status', '--porcelain', '--untracked-files=all'],
            capture_output=True, text=True, timeout=10,
        )
        if (
            branch.returncode == 0 and branch.stdout.strip() == 'main'
            and status.returncode == 0 and not status.stdout.strip()
        ):
            try:
                result['pending_pushed'] = _finish_pending_pushes(repo_root, state_dir)
            except Exception:
                pass
        result['restored'] = 'pending checkpoint recovery handled or held before repository preparation'
        return result
    try:
        result['restored'] = _restore_to_main(repo_root, state_dir)
    except Exception as exc:
        result['restored'] = f'error: {exc}'
    try:
        result['staged_promoted'] = _pickup_staged_promotions(repo_root, state_dir)
    except Exception:
        pass
    try:
        result['pending_pushed'] = _finish_pending_pushes(repo_root, state_dir)
    except Exception:
        pass
    try:
        result['pending_checkpoint_recovery'] = _unresolved_nonlegacy_push_pending(state_dir)
    except Exception:
        result['pending_checkpoint_recovery'] = True
    return result


async def _main_impl_body():
    _clear_result_entries_cache()
    set_config_path(CONFIG_PATH)
    config = load_config(CONFIG_PATH)
    from nanobot.runtime.session_clock import (
        PlannerBudgetConfigurationError,
        planner_phase_budget_enabled,
    )
    try:
        _planner_phase_budget_enabled = planner_phase_budget_enabled()
    except PlannerBudgetConfigurationError as exc:
        print(f"planning-session: configuration error ({exc})")
        return 1
    # #721: bounded, fail-open tag pruning — run once per bridge invocation
    # (this function runs exactly once per process, per `main()`'s docstring),
    # right after the concurrency lock in `main()` is held, before anything
    # else touches the shared checkout.
    _selfevo_repo_early = STATE_DIR.parent / 'eeebot-self-evolving'
    _prune_cycle_tags(_selfevo_repo_early)

    # #1083: keep usage evidence and serves confirmation refreshed once per
    # bridge run (fail-open, watermark-gated by 6h/git_head). Bypassed previously
    # whenever queued requests, already_handled, or early gate skips returned
    # before demand.collect_demand() was reached.
    try:
        from nanobot.runtime import usage_evidence

        usage_evidence.refresh_usage(STATE_DIR, _selfevo_repo_early)
        usage_evidence.confirm_serves(STATE_DIR, _selfevo_repo_early)
    except Exception:
        pass

    # #1222: the active goal id comes from the operator's goals/goal_text.json.
    # #913 made goals/registry.json primary and outbox/report.index.json a
    # fallback; both were written only by the coordinator and froze on
    # 2026-08-22 when it was deleted (#916/#923) — twelve days of reading a
    # dead file as the live goal. goal_text.json (seeded by deploy_release.sh)
    # has carried goal_id all along.
    from nanobot.runtime.goal_review import active_goal_id as _active_goal_id_from_canon

    goal_id = _active_goal_id_from_canon(STATE_DIR)
    # build_task's optional "Origin report" line; only the coordinator's
    # outbox ever supplied one.
    report_source = ''

    # #1684: publish the operator-readable derived view (charter + self-derived
    # priorities + ranked priority queue) to state/public/derived_view.json,
    # 0644, for the eeebot-publish uid. Fail-open by contract: the writer
    # never raises and records its own write failures in the cycle ledger.
    try:
        from nanobot.runtime.demand import publish_derived_view

        publish_derived_view(STATE_DIR, _selfevo_repo_early)
    except Exception:
        pass

    # ADR-034 rule 3 (pA review, #1947): the release charter is a more
    # fundamental precondition than the active goal id — checked here,
    # before no_active_goal and before any request is even looked up, so
    # an absent charter is never masked by the downstream no_active_goal/
    # already_handled early-outs, and no per-request side effect (diary
    # open, curator pickup, pending-push repair, further down the loop)
    # ever runs on a cycle that cannot proceed anyway. Diagnostics, health,
    # deploy rollback and the publisher (publish_derived_view, just above)
    # all keep running regardless — only task execution stops here. Same
    # "print the reason, return 0, no bookkeeping" shape as the
    # no_active_goal/already_handled/bridge_disabled siblings: no request
    # has been dequeued yet, so there is nothing to mark handled — the
    # next run's planning session starts from the same unresolved state.
    if read_charter_text(RELEASE_ROOT) == '':
        print(
            f'bridge: charter unavailable at {RELEASE_ROOT}; '
            'aborting run (no_charter), no subagent spawned'
        )
        print('no_charter')
        return 0

    if not goal_id:
        print('no_active_goal')
        return 0

    # ADR-034 F3: operator priorities are optional input, not the identity
    # gate for a cycle. Preserve an empty metadata goal_id when that document
    # is absent/unreadable; the request/cycle remains runnable.

    BRIDGE_STATE_DIR.mkdir(parents=True, exist_ok=True)
    from nanobot.runtime.session_clock import bridge_wall_deadline
    _bridge_wall_deadline = bridge_wall_deadline(_BRIDGE_PROCESS_START_MONO)

    _planning_cycle_id = f'cycle-{uuid.uuid4().hex[:12]}'

    # D9 (ADR-035 Test Contract): stopped state must return before stale-attempt
    # recovery as well as rest bookkeeping, repository preparation, or owner
    # admission. Kill recovery writes open-increment state; defer it until the
    # operator resumes so a stopped no-op preserves recovery evidence exactly.
    try:
        from nanobot.runtime import no_plan_recovery as _no_plan_recovery_gate

        if _no_plan_recovery_gate.load_state(STATE_DIR).stopped:
            print(
                'bridge: planner stopped (6 consecutive planner-family no_plan outcomes) -- '
                'no session until the operator resumes manually'
            )
            return 0
    except Exception:
        pass

    # D2 (ADR-035 Test Contract, #1942 B2): a running-attempt registration
    # with no terminal outcome by the time THIS cycle starts means the
    # process that wrote it (record_attempt_started, in _evaluate_candidate
    # below) died before reaching one -- a hard kill, or an exact imitation
    # of one. Converted to a pending open increment (interrupted_kill)
    # BEFORE the planning session runs, so it is surfaced exactly like any
    # other open increment (keep/edit/delete) rather than losing the
    # attempt silently. Deliberately placed here, not inside
    # _run_planning_session -- every _main_impl-level test in this file
    # stubs that function wholesale, and this check must still run.
    #
    # Round 4 external re-check, item P2-b (architect resolution
    # 2026-09-26): moved to BEFORE both pre-checks below (and before
    # repository/provider preparation) -- recovering a supply-classified
    # error creates a fresh backoff hold (record_supply_interruption), and
    # that hold must be visible to THIS SAME tick's own
    # open_increment.precheck() call, or the tick proceeds to spawn a
    # real planning session (and prepare the repo, and build a provider)
    # in the exact tick that just decided to back off.
    try:
        from nanobot.runtime import open_increment as _open_increment_killcheck

        _stale_running = _open_increment_killcheck.check_running_for_kill(STATE_DIR, _planning_cycle_id)
        if _stale_running:
            _stale_cycle_id = _stale_running.get('cycle_id', '')
            _stale_branch = _stale_running.get('branch', '')
            # N1 (round 2 external re-check, architect resolution
            # 2026-09-26): the attempt's OWN plan (record_attempt_started),
            # carried forward as the pending increment's plan_text -- a
            # later `keep`-confirm must hand the executor its real task
            # back, not a description of the kill. A registration written
            # before this field existed (or an unset one) falls back to
            # the old explanatory placeholder, never a blank plan.
            _stale_plan_text = _stale_running.get('plan_text') or (
                '(a prior attempt on this branch was interrupted before it '
                'reached a terminal outcome, and its own plan text was not '
                'recorded)'
            )
            # Round 2 external re-check, item 2 (architect resolution
            # 2026-09-26): a telemetry-confirmed `error` is classified
            # HERE, immediately, instead of the (never-run, since the
            # process that would have run it already died) in-tick
            # classifier round 1 assumed -- see
            # `check_running_for_kill`'s own docstring.
            if _stale_running.get('executor_status') == 'error':
                if _stale_running.get('error_class') == 'paused-supplier':
                    # C (round 3 external re-check, architect resolution
                    # 2026-09-26): without selfevo_repo, the hold's version
                    # snapshot is None -- planner_rest.snapshot_version
                    # returns None for a missing repo, so precheck reads
                    # every subsequent tick as "input_changed" and the
                    # backoff never actually holds.
                    _killcheck_result = _open_increment_killcheck.record_supply_interruption(
                        STATE_DIR, _stale_cycle_id,
                        retry_key=f"kill:{_stale_cycle_id}",
                        plan_text=_stale_plan_text,
                        candidate_id=None,
                        selfevo_repo=STATE_DIR.parent / 'eeebot-self-evolving',
                        branch=_stale_branch,
                    )
                else:
                    _killcheck_result = _open_increment_killcheck.record_defect_interruption(
                        STATE_DIR, _stale_cycle_id,
                        retry_key=f"kill:{_stale_cycle_id}",
                        plan_text=_stale_plan_text,
                        candidate_id=None,
                        branch=_stale_branch,
                    )
            else:
                _killcheck_result = _open_increment_killcheck.record_kill_interruption(
                    STATE_DIR, _stale_cycle_id,
                    retry_key=f"kill:{_stale_cycle_id}",
                    plan_text=_stale_plan_text,
                    candidate_id=None,
                    branch=_stale_branch,
                    executor_status=_stale_running.get('executor_status'),
                )
            # Codex re-check on `787c0acf` (P1): unlike the D1/repair
            # barriers, this stale-attempt recovery block used to discard
            # the writer's `.persisted` signal entirely -- a transient
            # write failure here left the dead attempt's `running`
            # registration reloadable as if nothing had happened, so
            # planning proceeded and a fresh `record_attempt_started`
            # could overwrite the only pointer to the interrupted branch.
            # Abort this tick with no bookkeeping (same shape as every
            # other unverified-persist barrier): the next tick's
            # kill-check finds the SAME stale `running` and retries.
            if not _killcheck_result.persisted:
                print(
                    f'bridge: kill-recovery interruption for {_stale_cycle_id} did not '
                    'verify as persisted; aborting this tick so the next kill-check retries'
                )
                return 0
    except Exception:
        pass

    # ADR-035 rest amendment (#1964): the harness pre-check runs before
    # repository preparation too -- a held tick touches neither the model
    # nor the checkout. Reads the SAME state _run_planning_session's own
    # (redundant, cheap) precheck reads further down; both must agree.
    from nanobot.runtime import planner_rest as _planner_rest_toplevel
    from nanobot.runtime.cycle_ledger import record_planning_session as _record_planning_session_toplevel

    _selfevo_repo_toplevel = STATE_DIR.parent / 'eeebot-self-evolving'
    _precheck_run, _precheck_reason = _planner_rest_toplevel.precheck(STATE_DIR, _selfevo_repo_toplevel)
    if not _precheck_run:
        _record_planning_session_toplevel(
            STATE_DIR, '', 'rest_unchanged',
            iterations_used=None, iterations_planned=None, reason=_precheck_reason,
        )
        _planner_rest_toplevel.record_held_tick(STATE_DIR, '')
        from nanobot.runtime import intent_journal as _bridge_intent_journal
        try:
            _bridge_cycle_owner_id = _begin_bridge_cycle_parent(STATE_DIR)
        except _bridge_intent_journal.JournalUnavailableError as exc:
            append_event(STATE_DIR, {
                'phase': 'bridge_cycle_intent_held', 'cycle_id': _planning_cycle_id,
                'reason': type(exc).__name__,
            })
            print(f'bridge: rest terminal held ({type(exc).__name__})')
            return 0
        _close_bridge_no_execution(
            STATE_DIR, _bridge_cycle_owner_id, _planning_cycle_id,
            'rest_unchanged',
        )
        print(f'bridge: rest pre-check held ({_precheck_reason}); no session, no repository preparation')
        return 0

    # Architect resolution 2026-09-25 (ADR-035 rule 3 / ADR-031 rule 2): a
    # plan interrupted by a supplier-side executor error holds sessions on
    # its OWN pre-check, same slot, separate state from planner_rest above
    # -- never counted as a rest or a no_plan.
    from nanobot.runtime import open_increment as _open_increment_toplevel

    _oi_precheck_run, _oi_precheck_reason = _open_increment_toplevel.precheck(STATE_DIR, _selfevo_repo_toplevel)
    if not _oi_precheck_run:
        _open_increment_toplevel.record_held_tick(STATE_DIR, '')
        print(
            f'bridge: open-increment pre-check held ({_oi_precheck_reason}); '
            'no session, no repository preparation'
        )
        return 0

    # #680 defense-in-depth (ADR-035 rest amendment, #1964): repository
    # preparation now runs exactly ONCE per started cycle, here, before any
    # request is even selected -- see `_prepare_repository_for_cycle`. This
    # is what a stray branch/dirty tree left by a PRIOR bridge invocation
    # gets cleaned up by, before anything (dedup checks, the opening diary
    # entry) assumes the checkout is on a clean `main`. `_write_diary_open_entry`
    # below does not itself checkout main -- it commits+pushes to whatever
    # is checked out, so a stray branch here would silently land the diary
    # commit off `main` (the "later work discarded" hazard the old in-loop
    # precondition-check's own comment named).
    #
    # If the checkout still cannot be repaired, no request has been looked
    # up yet -- there is no request to attribute a "blocked" result to, and
    # nothing here should be marked handled; the next invocation's own
    # pre-check/prep retries the same repair against the same queue.
    _prep_result = _prepare_repository_for_cycle(_selfevo_repo_toplevel, STATE_DIR)
    if _prep_result.get('pending_checkpoint_recovery'):
        print('bridge: pending checkpoint recovery settled or held; no new cycle dispatched this invocation')
        return 0
    if _prep_result['restored'] is not True:
        _prep_fail_reason = 'head_on_main_precondition_failed'
        if isinstance(_prep_result['restored'], str):
            _prep_fail_reason = f"dirty_tree: {_prep_result['restored']}"
        print(
            f'bridge: verify-clean precondition failed for {_selfevo_repo_toplevel} '
            f'({_prep_fail_reason}); aborting run, no subagent spawned'
        )
        append_event(STATE_DIR, {
            'phase': 'repo_preparation_failed',
            'cycle_id': '',
            'reason': _prep_fail_reason,
        })
        return 0

    # Start the bridge-cycle parent after existing preflight holds but before
    # proposer/planner activity. Started-empty owner recovery remains held until
    # the reviewed lifecycle reader and exact-revision checks are available.
    from nanobot.runtime import intent_journal as _bridge_intent_journal
    try:
        _bridge_cycle_owner_id = _begin_bridge_cycle_parent(STATE_DIR)
    except _bridge_intent_journal.JournalUnavailableError as exc:
        append_event(STATE_DIR, {
            'phase': 'bridge_cycle_intent_held', 'cycle_id': _planning_cycle_id,
            'reason': type(exc).__name__,
        })
        print(f'bridge: cycle owner held ({type(exc).__name__}); aborting before proposer')
        return 0
    _bridge_cycle_phase_heads: dict[str, str] = {}

    # ADR-035 rest amendment's drain rule (#1942): every queued proposer
    # request is marked superseded so the old rotation path below never
    # executes it -- its candidate keeps reaching the planner regardless,
    # via llm_proposer.proposer_candidate_items. Idempotent and cheap
    # (a glob + per-file read), safe to call unconditionally every cycle.
    llm_proposer.drain_queued_proposer_requests(STATE_DIR)

    # #707: the proposer's own candidate authoring keeps running, unconditional
    # every cycle per its own docstring (system-map freshness rides along) --
    # so a freshly-authored proposal is visible to THIS SAME planning session
    # via llm_proposer.proposer_candidate_items below.
    _selfevo_repo_for_proposer = STATE_DIR.parent / 'eeebot-self-evolving'
    from nanobot.runtime import intent_journal
    try:
        with intent_journal.route_parent_context(STATE_DIR, "proposer"):
            _proposer_title = llm_proposer.maybe_propose(STATE_DIR, _selfevo_repo_for_proposer)
    except intent_journal.JournalUnavailableError as exc:
        append_event(STATE_DIR, {
            'phase': 'proposer_intent_held', 'cycle_id': '',
            'reason': type(exc).__name__,
        })
        print(f'llm-proposer: intent journal held ({type(exc).__name__}); aborting cycle')
        return 0
    if _proposer_title:
        print(f'llm-proposer: queued {_proposer_title}')

    # ADR-035 rule 1 (#1942): the planning session runs here, before any
    # task exists for the cycle. provider/bus never depended on a specific
    # request -- moved up from their old post-selection position.
    #
    # Round 4 external re-check, item P2-b (architect resolution
    # 2026-09-26): the stale-attempt recovery check (D2) that used to
    # live here has MOVED to before both pre-checks above -- see the
    # comment there for why. `_planning_cycle_id` moved with it.
    # D9 (ADR-035 Test Contract, external review finding #9): stopped state
    # was checked before stale recovery and all cycle-start bookkeeping above.
    provider = _make_provider(config)
    bus = MessageBus()
    _planner_model = resolve_model('executor', config_fallback=config.tools.subagent.model)
    _planning_denied_paths = {(STATE_DIR / rel).resolve() for rel in _FITNESS_SIDECARS}
    try:
        _planning_result = await _run_planning_session(
            provider=provider, bus=bus, config=config, model=_planner_model,
            state_dir=STATE_DIR, selfevo_repo=_selfevo_repo_for_proposer,
            denied_paths=_planning_denied_paths, cycle_id=_planning_cycle_id,
            wall_deadline=_bridge_wall_deadline,
            planner_phase_budget=_planner_phase_budget_enabled,
        )
    except Exception as _planning_exc:
        print(f'planning-session: unexpected error ({_planning_exc})')
        _planning_result = {
            'ran': False, 'iterations_used': None, 'iterations_planned': None,
            'tampered_files': [], 'plan': None,
        }

    _plan = _planning_result.get('plan')
    if not _plan:
        _terminal_outcome = _planning_result.get('terminal_outcome')
        if _terminal_outcome in {'no_plan', 'rest', 'rest_unchanged'}:
            _close_bridge_no_execution(
                STATE_DIR, _bridge_cycle_owner_id, _planning_cycle_id,
                _terminal_outcome,
            )
        # Rule 1: "no plan is a recorded outcome, never an assignment" -- no
        # fallback lane, no rotation pickup. _run_planning_session already
        # journalled why (no_plan/malformed/refused/rest/rest_unchanged).
        print('bridge: no plan produced this cycle; no task chosen, no subagent spawned')
        return 0

    # "The executor receives this plan as its task" -- req/task are built
    # FROM the plan, never from a rotation-picked queue file. `candidate_id`
    # (optional) links to one of the ranked candidates the planner was
    # shown; its absence means a self-directed increment.
    _candidate_id = _plan.get('candidate_id') if isinstance(_plan.get('candidate_id'), str) else None
    _matched_candidate = None
    if _candidate_id:
        try:
            _all_candidates = demand.collect_demand(STATE_DIR, _selfevo_repo_for_proposer)
            _all_candidates = planner_candidates.merge_proposer_candidates(
                _all_candidates, llm_proposer.proposer_candidate_items(STATE_DIR),
            )
            _matched_candidate = next(
                (c for c in _all_candidates if c.get('id') == _candidate_id), None,
            )
        except Exception:
            _matched_candidate = None

    # ADR-035 rule 1 (#1942): "its plan is the executor's task" — the title
    # always comes from the planner's OWN wording, never a matched
    # candidate's summary (that would smuggle a proposer-authored title
    # back in through candidate_id resolution). affected_path is plumbing,
    # not a title, so it still resolves from the matched candidate when set.
    _plan_text = str(_plan.get('plan') or '').strip()
    _task_title = (_plan_text.splitlines()[0] if _plan_text else 'planner increment')[:120].strip()
    _plan_target_path = _matched_candidate.get('affected_path') or '' if _matched_candidate else ''

    # ADR-035 keep-work (#1942 B2): a `keep` decision on the pending open
    # increment resumes ITS cycle_id (so `_setup_cycle_branch` computes the
    # SAME branch name its checkpoint commits are already on), never a fresh
    # one -- `request_id` stays this session's own id for handled-marker/
    # telemetry bookkeeping, only `cycle_id` (branch-determining) changes.
    _resume_branch = _planning_result.get('resume_branch')
    _resume_cycle_id = _planning_result.get('resume_cycle_id')
    _resume_skip_opening_entry = bool(_planning_result.get('resume_skip_opening_entry'))

    req_path = None
    req = {
        'request_id': _planning_cycle_id,
        'cycle_id': _resume_cycle_id or _planning_cycle_id,
        'task_title': _task_title or 'planner increment',
        'semantic_task_id': _task_title or 'planner increment',
        'task': _plan_text,
        'target_path': _plan_target_path,
        'profile': FORCE_PROFILE or 'bounded_execution',
        'budget': FORCE_BUDGET or 'standard',
        'candidate_id': _candidate_id or '',
        # #1280/#1765 (ADR-035 rule 1, #1942): the executor LLM-error
        # retry-then-retire bound and the supplier-paused bypass both need
        # a key that survives across cycles -- request_id/cycle_id no
        # longer do (see _retry_key_for's docstring).
        'retry_key': _retry_key_for(_candidate_id, _task_title),
    }

    while True:
        request_id = req.get('request_id') or req.get('verification_task_id') or str(req_path)
        # Issue #675: attribute every LLM call this cycle makes to this bridge
        # invocation. This process runs once per cycle (asyncio.run(main()) via
        # cli_main()) and exits afterward, so there is no need to reset the
        # context — it never outlives this process.
        set_call_context(req.get('cycle_id') or request_id, "bridge")
        # #1280/#1765: the handled/retry bookkeeping keys on retry_key, not
        # request_id -- see _retry_key_for.
        _retry_key = req.get('retry_key') or request_id
        safe_id = _retry_key.replace('/', '_')[:120]
        handled_marker = BRIDGE_STATE_DIR / f'handled_{safe_id}.txt'
        # A freshly-minted cycle id can never already be handled -- there is
        # no rotation delivering the same planner-built request twice, so
        # this marker is created here for the FIRST time, not checked.

        # #720: cycle_id resolved once, up front, so every ledger row for this
        # cycle (write-ahead start, dedup, gate, terminal outcome) joins on the
        # same value. Branch is not known yet (resolved by _setup_cycle_branch
        # below) — the write-ahead row below records it as None.
        _cycle_id = str(req.get('cycle_id') or request_id)
        try:
            from nanobot import crash_record as _run_record
            _run_record.set_run_metadata(cycle_id=_cycle_id, request_id=request_id)
            _run_record.persist_run_attribution(
                state_root=STATE_DIR, cycle_id=_cycle_id, request_id=request_id
            )
        except Exception:
            pass
        # #720 piece 3: write-ahead cycle marker, appended BEFORE any dedup check
        # or subagent spawn — a crashed/timed-out cycle leaves this row with no
        # matching terminal outcome row, a deterministic recovery signal.
        record_cycle_started(
            STATE_DIR, _cycle_id, request_id, None,
            retry_key=req.get('retry_key'),
        )

        # #680 defense-in-depth (HEAD-on-main precondition) used to be
        # re-checked here, per request, with its own staged-promotions/
        # pending-push calls right after it. ADR-035 rest amendment
        # follow-up (#1942): repository preparation now runs exactly ONCE
        # per started cycle, at the top of this function, before any
        # request is even selected -- see `_prepare_repository_for_cycle`
        # and its call site above. Re-running `_restore_to_main` here too
        # was not a harmless safety net: a second restore could wipe
        # whatever the top-level call already did in between, the "bridge
        # resets curator outputs" defect class that ordering exists to
        # keep closed (test_repo_preparation_preserves_staged_and_pending).
        _selfevo_repo_check = STATE_DIR.parent / 'eeebot-self-evolving'
        # ADR-035 keep-work (#1942 B2): "one opening ... instead of writing a
        # new opening entry per attempt" -- a `keep` resume's opening entry
        # was already written before the interrupted attempt started
        # (ADR-028 rule 2), so this cycle writes no second one.
        #
        # Merge note (origin/main, #1985 et al.): main still carried the
        # OLD per-request precondition re-check (_precondition_checked)
        # and its own _pickup_staged_promotions/_finish_pending_pushes
        # calls here -- both already superseded on this branch by
        # _prepare_repository_for_cycle, which runs repo preparation
        # exactly ONCE per started cycle, before any request is even
        # selected (see its own docstring and #680/#1964). _precondition_checked
        # does not exist anywhere else on this branch; re-adding it (or
        # a second staged-promotions/pending-push pass) here would race
        # the already-completed top-level preparation, the exact
        # "curator outputs reset by the bridge" class that ordering
        # exists to keep closed.
        if _selfevo_repo_check.is_dir() and not _resume_skip_opening_entry:
            # ADR-028 rules 2-3 (#1811): this cycle's opening diary entry,
            # written and pushed to origin/main HERE — before the cycle
            # branch is even cut — so it needs no protection from the gate
            # verdict this cycle's own code will later receive.
            _write_diary_open_entry(
                _selfevo_repo_check, STATE_DIR, _cycle_id,
                req.get('task_title') or req.get('semantic_task_id') or 'subagent review task',
            )

        # #944/ADR-034 rule 2: read the executor mission's charter from
        # immutable goals.md at the release root, via read_charter_text's
        # resolver (no path constructed here), so build_task's
        # charter_in_system flag reflects reality. A2 is a mechanical
        # resolver migration, not a rule-5 rollout: folding the operator's
        # own priority section and the derived list in under their own
        # headings (rule 5) is ADR-034 A4's job, on top of A3's
        # source-tagged split. ADR-034 rule 3: the top-of-run charter gate
        # above already stopped this cycle if the charter were absent.
        #
        # ADR-034 rule 4 (A3): build_task's own `goal_text` PARAMETER has
        # been dead since #1727 — it `del`s it immediately on arrival at
        # BOTH of its call sites in this function (here and the repair-turn
        # call further down), replacing it with the one-line "operator
        # priority P<n> / not an operator priority" mission statement
        # instead. There is therefore nothing here to merge derived
        # priorities into or preserve `source` for — the goal_text/
        # merged_goal_text/filter_completed_priorities_from_goal_text/
        # marker-extraction chain this replaced computed a value build_task
        # discarded on receipt. Removed rather than migrated.
        try:
            _charter = read_charter_text(RELEASE_ROOT)
        except Exception:
            _charter = ''
        # #1222: the coordinator's per-goal subagent_policy (preferred_profile /
        # budget_class in goals/registry.json) went with the coordinator; the
        # live registry never carried the key, so this was always the default.
        profile = FORCE_PROFILE or req.get('profile') or 'bounded_execution'
        budget_class = FORCE_BUDGET or req.get('budget') or 'standard'
        gate_open = approval_open()
        mode_at_start = 'auto' if gate_open else 'strict'

        resolved_iterations = resolve_max_tool_iterations(config.agents.defaults.max_tool_iterations)
        task = build_task(
            req, '', report_source, state_dir=STATE_DIR,
            selfevo_repo_root=_selfevo_repo_check,
            max_iterations=resolved_iterations,
            charter_in_system=bool(_charter),
            declared_tool_names=EXECUTOR_TOOL_NAMES,
        )

        # Extract backlog title for MEMORY.md safety-net update after execution
        _source_artifact_path = req.get('source_artifact') or ''
        _artifact_data: dict = {}
        if _source_artifact_path and Path(_source_artifact_path).exists():
            try:
                _artifact_data = json.loads(Path(_source_artifact_path).read_text(encoding='utf-8'))
            except Exception:
                pass
        backlog_title: str = _artifact_data.get('next_bounded_candidate', {}).get('title', '')

        # #721: tag-first dedup — checked BEFORE the fuzzy keyword heuristic below.
        # An exact `cycle-<id>-success` tag means THIS cycle_id already completed
        # successfully (e.g. a retried/replayed request) — a structured, exact
        # match, unlike the keyword heuristic. Same-title-but-different-cycle_id
        # duplicates are NOT caught here (there is no tag for a different
        # cycle_id) — those are NOT caught here; the _recent_failure_match and
        # existence-index gates below are the remaining semantic-dup fallbacks.
        _cycle_success_tag = f'cycle-{_safe_ref_id(_cycle_id)}-success'
        _tag_provenance = _planning_result.get('verified_continuation')
        _tag_pending = None
        if isinstance(_tag_provenance, dict):
            try:
                from nanobot.runtime import open_increment as _tag_open_increment
                _tag_pending = _tag_open_increment.pending_open_increment(STATE_DIR)
            except Exception:
                _tag_pending = None
        _tag_conflict_continuation = bool(
            isinstance(_tag_provenance, dict)
            and _tag_provenance.get('decision') == 'keep'
            and _tag_provenance.get('resolve_saved') is True
            and isinstance(_tag_provenance.get('pending_before_resolve'), dict)
            and _tag_provenance.get('pending_before_resolve', {}).get('cycle_id') == _cycle_id
            and _tag_provenance.get('pending_before_resolve', {}).get('branch') == _tag_provenance.get('branch')
            and _tag_provenance.get('pending_before_resolve', {}).get('reason') == _tag_provenance.get('reason')
            and _tag_provenance.get('pending_before_resolve', {}).get('retry_key') == _tag_provenance.get('retry_key')
            and _tag_provenance.get('cycle_id') == _cycle_id
            and _tag_provenance.get('branch') == _resume_branch
            and _tag_provenance.get('pending_after_resolve') == _tag_pending
            and isinstance(_tag_pending, dict)
            and _tag_pending.get('cycle_id') == _tag_provenance.get('cycle_id')
            and _tag_pending.get('branch') == _tag_provenance.get('branch')
            and _tag_pending.get('reason') == _tag_provenance.get('reason')
            and _tag_pending.get('retry_key') == _tag_provenance.get('retry_key')
            and _tag_pending.get('resumed_by') == _tag_provenance.get('deciding_cycle_id')
        )
        if _cycle_tag_exists(_selfevo_repo_check, _cycle_success_tag):
            _close_bridge_duplicate_suppressed(
                STATE_DIR, _bridge_cycle_owner_id, _cycle_id,
            )
            print(f'bridge: cycle {_cycle_id} already tagged {_cycle_success_tag}; skipping subagent spawn')
            if _tag_conflict_continuation:
                from nanobot.runtime.cycle_ledger import append_event as _append_cycle_event
                _append_cycle_event(STATE_DIR, {
                    'phase': 'open_increment_continuation_conflict',
                    'cycle_id': _cycle_id,
                    'reason': 'success_tag_present',
                })
            handled_marker.write_text(str(req_path), encoding='utf-8')
            _write_bridge_completed_result(
                state_dir=STATE_DIR,
                req=req,
                request_id=request_id,
                cycle_id=req.get('cycle_id') or '',
                goal_id=goal_id,
                files_changed=[],
                commits_pushed=0,
                result_status='already_done',
                backlog_title=backlog_title,
                key_learnings=[
                    f'Cycle {_cycle_id} already carries a success tag ({_cycle_success_tag}) — an '
                    'exact retry/replay of a completed cycle. Skipped without spawning a subagent.',
                ],
            )
            record_dedup_decision(STATE_DIR, _cycle_id, 'skipped_duplicate', f'tag:{_cycle_success_tag}')
            _v, _vr = _derive_cycle_verdict('skipped-duplicate', 'already_done_tag')
            record_cycle_outcome(
                STATE_DIR, _cycle_id, 'skipped-duplicate', 'already_done_tag', [], None,
                verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                real_result=_real_result_ledger_inputs({'result_status': 'already_done', 'status': 'already_done', 'materialized_from': 'bridge_llm_execution'}),
            )
            _tag_cycle_post(_selfevo_repo_check, _cycle_id, 'skipped-duplicate', tag_suffix='skipped-already-done')
            _record_diary_fitness_marker(STATE_DIR, _cycle_id)
            # ADR-035 rest amendment (#1964): a duplicate is a recorded
            # outcome, never a reason to substitute another item -- there is
            # exactly one candidate per cycle now (the plan's own choice),
            # so a dup match ends the run. The evidence reaches exactly the
            # next planning session.
            planner_dedup_evidence.record_rejected_duplicate(
                STATE_DIR, _cycle_id, req.get('task_title') or '',
                _safe_rev_parse(_selfevo_repo_check, 'HEAD'),
                f'already_done_tag:{_cycle_success_tag}',
            )
            return 0

        # #713/#736: resolve the duplicate-check title and target path used by
        # the _recent_failure_match and existence-index gates below.
        # (The fuzzy git-log gate _task_already_done was retired in #1333 —
        # 163 historical rows, 0 since 2026-07-15, zero live producers.)
        # Title priority: coordinator backlog_title > req.task_title > req.semantic_task_id.
        _dup_check_title = (
            backlog_title
            or req.get('task_title')
            or req.get('semantic_task_id')
            or ''
        )
        try:
            _target_path = _extract_target_path(req)
        except Exception:
            _target_path = None

        # #716: _recent_failure_match is a bounded-recency (default 24h) check
        # over recent bridge results. A proposal that was blocked/rolled-back/
        # produced no commit is not in git log at all, so it can be re-proposed
        # and re-spawned every cycle. This suppression adds a separate pre-spawn
        # guard that does not affect [Done] bookkeeping — only prevents
        # re-spawning the same rejected work within the suppression window.
        #
        # #2050 H1: the gate DOES apply to a continuation of the pending open
        # increment. An interruption is not failure history (see
        # _INTERRUPTED_ROLLBACK_REASONS), so a `keep` after an interruption
        # passes; after a GENUINE failure of the continuation it is
        # suppressed and recorded as rejected_duplicate, which the next
        # planning session is guaranteed to see (H2) -- so it edits or
        # deletes instead of re-running a failing increment every cycle
        # (record_attempt_finished never clears `pending`).
        _recent_failure_title = None
        if _dup_check_title:
            _recent_failure_title = _recent_failure_match(
                _dup_check_title, STATE_DIR, target_path=_target_path,
            )
        if _recent_failure_title:
            _close_bridge_duplicate_suppressed(
                STATE_DIR, _bridge_cycle_owner_id, _cycle_id,
            )
            print(
                f'bridge: task "{_dup_check_title[:60]}" matches recent failure/rejection '
                f'"{_recent_failure_title[:60]}" (within {FAILURE_SUPPRESS_HOURS}h); '
                'skipping subagent spawn'
            )
            handled_marker.write_text(str(req_path), encoding='utf-8')
            _write_bridge_completed_result(
                state_dir=STATE_DIR,
                req=req,
                request_id=request_id,
                cycle_id=req.get('cycle_id') or '',
                goal_id=goal_id,
                files_changed=[],
                commits_pushed=0,
                result_status='blocked',
                backlog_title=backlog_title,
                delivered=False,
                key_learnings=[
                    f'Task "{_dup_check_title[:60]}" matches recently-failed/rejected proposal '
                    f'"{_recent_failure_title[:60]}" (within {FAILURE_SUPPRESS_HOURS}h); suppressed '
                    'to avoid re-spawning the same rejected work. Not marked [Done] — this is a '
                    'suppression, not completion.',
                ],
                rollback={
                    'integrated': False,
                    'reason': 'recent_duplicate_failure',
                },
            )
            # #757: record the matched HISTORICAL title, not the proposal's
            # own title — matched_against must say what it actually matched.
            record_dedup_decision(STATE_DIR, _cycle_id, 'skipped_recent_failure', _recent_failure_title)
            _v, _vr = _derive_cycle_verdict('skipped-duplicate', 'recent_duplicate_failure')
            record_cycle_outcome(
                STATE_DIR, _cycle_id, 'skipped-duplicate', 'recent_duplicate_failure', [], None,
                verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                real_result=_real_result_ledger_inputs({'result_status': 'blocked', 'status': 'blocked', 'materialized_from': 'bridge_llm_execution'}),
                delivered=False,
            )
            # #721: no cycle branch on this path — tag at current HEAD.
            _tag_cycle_post(_selfevo_repo_check, _cycle_id, 'skipped-duplicate', tag_suffix='skipped-recent-failure')
            _record_diary_fitness_marker(STATE_DIR, _cycle_id)
            # ADR-035 rest amendment (#1964): recorded outcome, no substitute.
            planner_dedup_evidence.record_rejected_duplicate(
                STATE_DIR, _cycle_id, _dup_check_title,
                _safe_rev_parse(_selfevo_repo_check, 'HEAD'),
                f'recent_duplicate_failure:{_recent_failure_title}',
            )
            return 0
        _continuation = _planning_result.get('verified_continuation')
        _continuation_reason = (
            _continuation.get('reason') if isinstance(_continuation, dict) else None
        )
        _pending_after_resolve = None
        if isinstance(_continuation, dict):
            try:
                from nanobot.runtime import open_increment as _continuation_state
                _pending_after_resolve = _continuation_state.pending_open_increment(STATE_DIR)
            except Exception:
                _pending_after_resolve = None
        _is_verified_continuation = bool(
            isinstance(_continuation, dict)
            and _continuation.get('decision') == 'keep'
            and _continuation.get('resolve_saved') is True
            and isinstance(_continuation.get('pending_before_resolve'), dict)
            and _continuation.get('pending_after_resolve') == _pending_after_resolve
            and isinstance(_pending_after_resolve, dict)
            and _continuation.get('deciding_cycle_id')
            and _continuation.get('cycle_id')
            and _continuation.get('branch')
            and _continuation.get('cycle_id') == _cycle_id
            and _resume_cycle_id == _cycle_id
            and _resume_branch == _continuation.get('branch')
            and _continuation_reason in _INTERRUPTED_ROLLBACK_REASONS
            and _pending_after_resolve.get('cycle_id') == _cycle_id
            and _continuation.get('pending_before_resolve', {}).get('cycle_id') == _cycle_id
            and _continuation.get('pending_before_resolve', {}).get('branch') == _resume_branch
            and _continuation.get('pending_before_resolve', {}).get('reason') == _continuation_reason
            and _continuation.get('pending_before_resolve', {}).get('retry_key') == _continuation.get('retry_key')
            and _pending_after_resolve.get('branch') == _resume_branch
            and _pending_after_resolve.get('reason') == _continuation_reason
            and _pending_after_resolve.get('resumed_by') == _continuation.get('deciding_cycle_id')
        )

        _existence_match = (
            find_duplicate_script(STATE_DIR, _selfevo_repo_check, _dup_check_title, _target_path)
            if _dup_check_title else None
        )

        # #750: the two checks above are exact/keyword title matching — they
        # miss SEMANTIC near-duplicates whose title shares no literal words
        # with the past commit/failure (e.g. "monitor RAM and memory usage"
        # vs. an existing track_memory.py — the overnight #750 evidence).
        # find_duplicate_script incrementally reindexes a local FTS5
        # existence index (scripts + past titles + hypotheses) and flags a
        # duplicate-suspect SCRIPT hit via word-overlap over the FTS
        # candidates. Fail-open by construction (see
        # nanobot.runtime.existence_index) — any internal error yields None,
        # so this branch is a pure ADDITION to the dedup gate, never a new
        # way to block a legitimately novel proposal.
        if _existence_match and not _is_verified_continuation:
            _close_bridge_duplicate_suppressed(
                STATE_DIR, _bridge_cycle_owner_id, _cycle_id,
            )
            print(
                f'bridge: task "{_dup_check_title[:60]}" is a semantic near-duplicate of '
                f'existing {_existence_match} (existence index); skipping subagent spawn'
            )
            handled_marker.write_text(str(req_path), encoding='utf-8')
            _write_bridge_completed_result(
                state_dir=STATE_DIR,
                req=req,
                request_id=request_id,
                cycle_id=req.get('cycle_id') or '',
                goal_id=goal_id,
                files_changed=[],
                commits_pushed=0,
                result_status='blocked',
                backlog_title=backlog_title,
                delivered=False,
                key_learnings=[
                    f'Task "{_dup_check_title[:60]}" matched an existing artifact '
                    f'({_existence_match}) via the #750 existence index (semantic '
                    'word-overlap, not exact title match); suppressed to avoid shipping '
                    'a near-duplicate script. Not marked [Done] — this is a suppression, '
                    'not completion.',
                ],
                rollback={
                    'integrated': False,
                    'reason': 'existence_index_duplicate',
                },
            )
            record_dedup_decision(
                STATE_DIR, _cycle_id, 'skipped_duplicate', f'existence-index:{_existence_match}',
            )
            _v, _vr = _derive_cycle_verdict('skipped-duplicate', 'existence_index_duplicate')
            record_cycle_outcome(
                STATE_DIR, _cycle_id, 'skipped-duplicate', 'existence_index_duplicate', [], None,
                verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                real_result=_real_result_ledger_inputs({'result_status': 'blocked', 'status': 'blocked', 'materialized_from': 'bridge_llm_execution'}),
                delivered=False,
            )
            # #721: no cycle branch on this path — tag at current HEAD.
            _tag_cycle_post(_selfevo_repo_check, _cycle_id, 'skipped-duplicate', tag_suffix='skipped-existence-duplicate')
            _record_diary_fitness_marker(STATE_DIR, _cycle_id)
            # ADR-035 rest amendment (#1964): recorded outcome, no substitute.
            planner_dedup_evidence.record_rejected_duplicate(
                STATE_DIR, _cycle_id, _dup_check_title,
                _safe_rev_parse(_selfevo_repo_check, 'HEAD'),
                f'existence_index_duplicate:{_existence_match}',
            )
            return 0

        elif _is_verified_continuation:
            if _existence_match:
                from nanobot.runtime.cycle_ledger import append_event as _append_cycle_event
                _append_cycle_event(STATE_DIR, {
                    'phase': 'open_increment_continuation_exempt',
                    'cycle_id': _cycle_id,
                    'branch': _resume_branch,
                    'matched_artifact': str(_existence_match),
                })
                # A keep-resumed increment is the same work whose partial
                # artifact the index found. Log the real hit and its narrow
                # identity-bound exemption; the lookup did run.
                _record_guard_key_event(
                    STATE_DIR, 'existence_index', 'continuation_exempt',
                    _dup_check_title or '', str(_existence_match),
                    lookup='bridge_dedup_gate', legacy_outcome='continuation_exempt',
                )
            else:
                _record_guard_key_event(
                    STATE_DIR, 'existence_index', 'miss', _dup_check_title or '', _target_path or '',
                    lookup='bridge_dedup_gate', legacy_outcome='miss',
                )
            record_dedup_decision(STATE_DIR, _cycle_id, 'proceeded', None)
        else:
            _record_guard_key_event(
                STATE_DIR, 'existence_index', 'miss', _dup_check_title or '', _target_path or '',
                lookup='bridge_dedup_gate', legacy_outcome='miss',
            )
            # #720 piece 4: neither pre-spawn suppression fired — the dedup
            # heuristic's own "proceeded" decision, so #705 can measure the
            # heuristic's false-positive rate (matched vs. proceeded counts).
            record_dedup_decision(STATE_DIR, _cycle_id, 'proceeded', None)

        # #733: non-duplicate request found — exit the bulk-skip loop and fall
        # through to the normal single-spawn path below (still exactly one
        # _setup_cycle_branch/spawn per run, S6 unchanged).
        break

    # One-time migration: backfill backlog_title into existing result files.
    # #1727: _get_previous_attempts() itself now matches by semantic_task_id
    # or target_path, not by title, but backlog_title is still the display
    # label _recent_activity_context()'s "recently rejected" listing uses.
    _results_dir_mig = STATE_DIR / 'subagents' / 'results'
    _mig_count = _migrate_backlog_title_in_results(_results_dir_mig)
    if _mig_count:
        print(f'migration: backfilled backlog_title in {_mig_count} result file(s)')

    # #1072: repair existing parent links in tree.json using git ancestry
    try:
        from nanobot.runtime.evolution_tree import migrate_tree_ancestry
        _selfevo_repo_mig = STATE_DIR.parent / 'eeebot-self-evolving'
        _tree_mig = migrate_tree_ancestry(STATE_DIR, repo_root=_selfevo_repo_mig)
        if _tree_mig.get("repaired", 0) > 0:
            print(f'migration: repaired {_tree_mig["repaired"]} parent link(s) in evolution tree')
    except Exception:
        pass

    # provider/bus were already created above, before the planning session --
    # the executor reuses them; only its MODEL can still be a per-request/lane
    # override (the planner used the plain default, since no request existed
    # yet when it ran).
    bridge_model = _executor_model_for_request(req, request_id, _planner_model, STATE_DIR)
    config.agents.defaults.model = bridge_model
    TARGET_WORKSPACE.mkdir(parents=True, exist_ok=True)
    (TARGET_WORKSPACE / '.nanobot' / 'subagents').mkdir(parents=True, exist_ok=True)

    # ── Cycle-branch isolation (R8/R9) ───────────────────────────────────────
    # Every cycle runs on its own selfevo/cycle-<id> branch off origin/main, so
    # the subagent (or an errant self-push) can only ever publish that branch —
    # origin/main advances only via _integrate_cycle_to_main() below, and only
    # after the smoke gate passes (R12-R15).
    async def _evaluate_candidate(cand_cycle_id: str, do_integration: bool, meas_metric: str = "") -> dict:
        _cycle_id = cand_cycle_id
        _handled_disposition: str | None = None
        _selfevo_repo = STATE_DIR.parent / 'eeebot-self-evolving'
        # A second, targeted _restore_to_main -- NOT a full
        # _prepare_repository_for_cycle repeat (#1942 follow-up on the ADR-035
        # rest amendment). Between the top-level prep call and here, the
        # bulk-skip loop's "no request found" branch may have called
        # llm_proposer.maybe_propose(), which fail-open-writes an UNCOMMITTED
        # docs/SYSTEM_MAP.md into this same checkout "regardless of the
        # kill-switch... every cycle" (llm_proposer.py's own docstring) --
        # exactly the dirty tree _setup_cycle_branch below refuses to branch
        # from. Nothing legitimate is left uncommitted at this point (the
        # opening diary entry above already committed AND pushed), so
        # discarding whatever is here is safe -- this is not the "second
        # restore wipes curator work" hazard the single-call-site ordering
        # in _prepare_repository_for_cycle guards against.
        _restore_to_main(_selfevo_repo, STATE_DIR)
        _candidate_max_call_gap_s: float | None = None

        # _cycle_id was already resolved up front (right after request_id, before
        # the write-ahead ledger marker) — reused here unchanged.
        # ADR-035 keep-work (#1942 B2): a `keep` decision resumes its OWN
        # cycle branch with checkpoint commits intact -- `_cycle_id` was
        # already routed to `_resume_cycle_id` above, so a match here means
        # this IS that resumed cycle, never a coincidence with an unrelated
        # fresh cycle_id.
        _reuse_branch = bool(_resume_branch and _resume_cycle_id and _cycle_id == _resume_cycle_id)
        _cycle_setup = _setup_cycle_branch(
            _selfevo_repo, _cycle_id, STATE_DIR, reuse_existing_branch=_reuse_branch,
        )
        cycle_branch = _cycle_setup['branch']
        main_sha_before = _cycle_setup['main_sha']
        # #877: the real, unswitched origin/main sha observed at setup time —
        # distinct from main_sha_before whenever a line switch occurred. Used
        # for out-of-band-drift detection (#846) and as the integration push's
        # force-with-lease value; falls back to main_sha_before for a
        # setup-failure dict that never reached the rev-parse (both are '').
        _origin_main_observed = _cycle_setup.get('origin_main_sha') or main_sha_before

        if not _cycle_setup['ok']:
            print(f"cycle-branch setup failed ({_cycle_setup['reason']}); recording blocked result, no subagent spawned")
            _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
            handled_marker.write_text(str(req_path), encoding='utf-8')
            _write_bridge_completed_result(
                state_dir=STATE_DIR,
                req=req,
                request_id=request_id,
                cycle_id=req.get('cycle_id') or '',
                goal_id=goal_id,
                files_changed=[],
                commits_pushed=0,
                result_status='blocked',
                backlog_title=backlog_title,
                delivered=False,
                key_learnings=[
                    f"Cycle-branch setup failed ({_cycle_setup['reason']}); "
                    'the eeebot-self-evolving checkout was left untouched, no subagent was spawned.',
                ],
                rollback={
                    'integrated': False,
                    'cycle_branch': cycle_branch,
                    'main_sha_before': main_sha_before,
                    'main_sha_after': main_sha_before,
                    'reason': _cycle_setup['reason'],
                },
            )
            _v, _vr = _derive_cycle_verdict('failed', _cycle_setup['reason'])
            record_cycle_outcome(
                STATE_DIR, _cycle_id, 'failed', _cycle_setup['reason'], [], cycle_branch,
                verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                real_result=_real_result_ledger_inputs({'result_status': 'blocked', 'status': 'blocked', 'materialized_from': 'bridge_llm_execution'}),
                delivered=False,
            )
            # #721: cycle branch setup itself failed — tag at main_sha_before
            # (may be '' if even the pre-checkout rev-parse failed; _tag_cycle_post
            # falls back to current HEAD in that case).
            _tag_cycle_post(_selfevo_repo, _cycle_id, 'failed', main_sha_before)
            return {'status': 0}

        # #721: pre-cycle tag at main_sha_before, right after cycle-branch setup
        # succeeds — the pre half of the pre/post bracket (see _tag_cycle_pre).
        _tag_cycle_pre(_selfevo_repo, _cycle_id, main_sha_before)
        from nanobot.runtime import phase_checkpoint as _phase_checkpoint
        _bridge_checkpoint_enabled = bool(do_integration)
        if _bridge_checkpoint_enabled:
            try:
                # Bind phase identity to this already-established retained ref,
                # not to the integration base. Keep main_sha_before unchanged
                # for later merge ancestry and integration evidence.
                _post_execution_admitted_head = _begin_bridge_post_execution_checkpoint(
                    STATE_DIR, _bridge_cycle_owner_id, cycle_id=_cycle_id,
                    branch=cycle_branch, integration_base_sha=main_sha_before,
                    repo_root=_selfevo_repo,
                )
            except _phase_checkpoint.CheckpointError as exc:
                print(f'bridge: post-execution checkpoint held ({type(exc).__name__}); no executor spawned')
                return {'status': 0}

        # D2 (ADR-035 Test Contract, #1942 B2): register the in-flight
        # attempt BEFORE the executor can be killed -- cycle-branch setup
        # just succeeded, the subagent has not spawned yet. Cleared only by
        # a terminal outcome (record_cycle_outcome -> record_attempt_finished);
        # a kill between here and that terminal write leaves this standing
        # for the next cycle's kill-check to find.
        try:
            from nanobot.runtime import open_increment as _open_increment_register

            # N1 (round 2 external re-check, architect resolution
            # 2026-09-26): the attempt's OWN plan, so a later kill-recovery
            # can hand it back verbatim instead of an explanatory placeholder.
            _registration_persisted = _open_increment_register.record_attempt_started(
                STATE_DIR, _cycle_id, cycle_branch, plan_text=req.get('task') or '',
            )
        except Exception:
            _registration_persisted = False

        if not _registration_persisted:
            # N4 (round 2 external re-check, architect resolution
            # 2026-09-26): this write is a correctness prerequisite, not
            # optional telemetry -- an unwritable open-increment state
            # destination means a kill during this attempt would leave NO
            # resumable registration at all. Stop before the executor
            # spawns, same shape as the cycle-setup-failed block above.
            print('open-increment registration failed to persist; recording blocked result, no subagent spawned')
            _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
            handled_marker.write_text(str(req_path), encoding='utf-8')
            _write_bridge_completed_result(
                state_dir=STATE_DIR, req=req, request_id=request_id,
                cycle_id=req.get('cycle_id') or '', goal_id=goal_id,
                files_changed=[], commits_pushed=0, result_status='blocked',
                backlog_title=backlog_title,
                key_learnings=[
                    'The open-increment running registration failed to persist; '
                    f'{cycle_branch} left untouched, no subagent was spawned.'
                ],
                rollback={
                    'integrated': False, 'cycle_branch': cycle_branch,
                    'main_sha_before': main_sha_before, 'main_sha_after': main_sha_before,
                    'reason': 'registration_failed',
                },
            )
            _v, _vr = _derive_cycle_verdict('failed', 'registration_failed')
            record_cycle_outcome(
                STATE_DIR, _cycle_id, 'failed', 'registration_failed', [], cycle_branch,
                verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                real_result=_real_result_ledger_inputs({'result_status': 'blocked', 'status': 'blocked', 'materialized_from': 'bridge_llm_execution'}),
            )
            _tag_cycle_post(_selfevo_repo, _cycle_id, 'failed', main_sha_before)
            return {'status': 0}

        # #2010: proposer-request retirement moved past mgr.spawn() and the
        # confirmed _subagent_task_id below -- see the block right after
        # that check. Retiring here (right after registration, before
        # SubagentManager construction/spawn) meant a prompt-build or spawn
        # failure still retired the request with no executor ever having run.

        # #718: the subagent must write into the git checkout the bridge branches,
        # commits, gates, and integrates (_selfevo_repo) — not TARGET_WORKSPACE
        # (the deployed release tree in prod, which is not a git repo and is never
        # synced from _selfevo_repo). Constructed here, after _selfevo_repo is
        # defined and validated by _cycle_setup['ok'] above, so the subagent lands
        # on the checked-out cycle branch. restrict_to_workspace=False already
        # leaves no fencing behavior to change.
        # #1725: charter_text is kept for the fail-open prompt-dump fallback
        # below (mgr._build_subagent_prompt absent — old bridge-test doubles
        # only); the executor no longer receives it as a system_context tail
        # — ContextBuilder(release_root=RELEASE_ROOT) loads goals.md/
        # IDENTITY.md itself, inside the fit and its telemetry.
        charter_text = read_charter_text(RELEASE_ROOT)
        # #939 Part E: builtins irrelevant to the self-evolving loop are excluded
        # from the subagent skills summary to reduce context noise.  The list is
        # closed here (bridge-side, not instance-controlled) — instance code cannot
        # widen or override it.
        # #958 Part B: add cron, summarize, github (never used by the loop).
        # #1857: the single home for this list is skills_index.LOOP_EXCLUDED_SKILLS
        # -- the generated skills/index.md must agree with what the executor's
        # own prompt excludes, or the index would list a skill the loop's
        # prompt tells it does not exist.
        from nanobot.runtime.skills_index import LOOP_EXCLUDED_SKILLS as _LOOP_EXCLUDED_SKILLS_TUPLE
        _LOOP_EXCLUDED_SKILLS = list(_LOOP_EXCLUDED_SKILLS_TUPLE)
        _denied_sidecar_paths = {
            (STATE_DIR / rel).resolve() for rel in _FITNESS_SIDECARS
        }
        mgr = SubagentManager(
            provider=provider,
            workspace=_selfevo_repo,
            bus=bus,
            model=config.agents.defaults.model,
            web_search_config=config.tools.web.search,
            web_proxy=config.tools.web.proxy,
            web_tools_enabled=False,
            exec_config=config.tools.exec,
            subagent_config=config.tools.subagent,
            restrict_to_workspace=False,
            denied_paths=_denied_sidecar_paths,
            max_running=config.tools.subagent.max_running,
            # Issue #578: reuse the same cap as the main agent (agents.defaults.maxToolIterations)
            # instead of the SubagentManager default of 15 — one consistent value end-to-end.
            # Issue #906: SELFEVO_MAX_TOOL_ITERATIONS (operator preset knob) overrides the
            # config value when set to a valid positive int; fail-open to config otherwise.
            max_iterations=resolved_iterations,
            # #1725 (ADR-022): the loop profile loads IDENTITY.md/SOUL.md/
            # goals.md/USER.md/OPERATING.md itself, under the fit's own cap
            # and telemetry — no more post-fit system_context tail.
            release_root=RELEASE_ROOT,
            # #939 Part C: skill-fitness instrumentation context.  The bridge
            # supplies repo + cycle context so skill_fitness.py can resolve the
            # last-edit commit of each SKILL.md and apply the birth-use guard.
            skill_fitness_state_dir=STATE_DIR,
            skill_fitness_repo=_selfevo_repo,
            skill_fitness_cycle_id=_cycle_id,
            skill_fitness_cycle_base_sha=main_sha_before,
            # #939 Part E: suppress loop-irrelevant builtin skills.
            excluded_skill_names=_LOOP_EXCLUDED_SKILLS,
            telemetry_component="executor",
            intent_state_root=STATE_DIR,
            intent_owner_id=_bridge_cycle_owner_id,
            # ADR-035 keep-work (#1942 B2): commit checkpoints to the cycle
            # branch as the executor goes, so a kill loses minutes, not the
            # whole attempt.
            checkpoint_commits=True,
            # D3 (ADR-035 Test Contract): bind checkpoints to THIS spawn's
            # resolved branch, exactly -- never a prefix guess from HEAD.
            expected_cycle_branch=cycle_branch,
            wall_deadline=_bridge_wall_deadline,
        )

        # Capture HEAD SHA before spawn so we can count subagent commits correctly,
        # even when the subagent pushes itself (harmless under isolation: the
        # checkout sits on the cycle branch, so a bare self-push can only publish
        # that branch, never origin/main). ATTEMPT base -- the exact SHA HEAD sat
        # at when THIS attempt's subagent was about to spawn.
        _pre_spawn_sha_file = STATE_DIR / 'bridge_pre_spawn.sha'
        _pre_spawn_sha = _capture_pre_spawn_sha(_selfevo_repo, _pre_spawn_sha_file)

        # D5 (ADR-035 Test Contract, external review finding #5): the
        # INCREMENT base, used for every "is there work" accounting question
        # below (commit counts, files_changed, artificiality, test-weakening,
        # closing-commit eligibility) -- deliberately NOT `_pre_spawn_sha`.
        # For a `keep`-resumed attempt, `_pre_spawn_sha` is captured AFTER the
        # branch is checked out with its retained checkpoints already on it,
        # so counting from there makes those checkpoints invisible: a resumed
        # executor that only verifies retained work (no new commit) would
        # read as "no new commits, nothing to do", and a resumed executor
        # that adds one finishing commit would have files_changed cover only
        # that commit's paths, silently dropping the retained ones. The
        # increment's own base -- merge-base(origin/main, cycle_branch) --
        # is the SAME for a fresh cycle (nothing has diverged from main yet,
        # so it equals main_sha_before) and correctly covers every commit on
        # the branch, across every attempt, for a resumed one.
        _increment_base = main_sha_before
        if _reuse_branch:
            import subprocess as _sp_increment_base
            try:
                _mb = _sp_increment_base.run(
                    _git_cmd(_selfevo_repo) + ['merge-base', 'origin/main', cycle_branch],
                    capture_output=True, text=True,
                )
                if _mb.returncode == 0 and _mb.stdout.strip():
                    _increment_base = _mb.stdout.strip()
            except Exception:
                pass

        # #678 F2: baseline test count at origin/main, captured via git blobs (no
        # checkout needed — the shared checkout already moved to the cycle branch
        # above). Used by _run_smoke_tests_with_shrink_guard to fail the gate if the
        # cycle's tree collects fewer tests than main had before this cycle.
        _baseline_test_count = _count_tests_at_ref(_selfevo_repo, 'origin/main')
        # #846: baseline test FUNCTION NAMES at the same ref — see
        # _run_smoke_tests_with_shrink_guard for why count alone is insufficient.
        _baseline_test_names = _test_function_names_at_ref(_selfevo_repo, 'origin/main')

        import subprocess as _sp
        files_changed: list[str] = []
        cycle_commit_count = 0
        commits_pushed = 0
        _auto_committed = False
        # D6 (ADR-035 Test Contract): set True only when the checkpoint-only
        # closing-commit marker was ATTEMPTED and failed -- never for a
        # branch that didn't need one (a real, non-artificial commit already
        # exists).
        _closing_commit_failed = False
        _cycle_tier = 'script'  # #812: 'script' | 'runtime' (set by surface classify below)
        _candidate_max_call_gap_s: float | None = None
        _last_call_gap_manager = None
        _integrated = False
        _delivered = False
        _service_only = False
        _rollback_reason: 'str | None' = None
        # #678 F1/F3: mutation-surface / blocked-pattern violations across ALL cycle
        # commits (not just the auto-commit fallback) — populated below once
        # files_changed is known, enforced as a hard block in the gate decision.
        _mutation_violations: 'list[str]' = []
        _blocked_pattern_violations: 'list[str]' = []
        # #1119: deterministic test-weakening detector state — recomputed at the
        # same points as the mutation-surface violations above (initial commit,
        # every repair retry, final pre-gate recompute).
        _test_weakening_blocked = False
        _test_weakening_hard: 'list[str]' = []
        _test_weakening_soft: 'list[str]' = []
        main_sha_after = main_sha_before
        _repair_attempts = 0
        # #1546: task_ids of each repair-turn spawn, oldest first — used after
        # the repair loop to find the most recent attempt that actually
        # completed (status "ok"), since the primary spawn's own answer can
        # be superseded by a later repair that fixed what the primary missed.
        _repair_task_ids: 'list[str]' = []
        # Round 3 external re-check, item 1 (architect resolution
        # 2026-09-26): "its commits integrate only if the repair session's
        # OWN telemetry has status=ok. Otherwise the cycle is unfinished:
        # interrupted, by error class. Same barrier as for the primary
        # executor." Set the moment a repair attempt's own status is read
        # as anything other than 'ok' -- checked once, right after the
        # repair while-loop, below.
        _repair_unfinished_status: 'str | None' = None
        _repair_unfinished_task_id: 'str | None' = None
        _smoke_passed = True
        _smoke_ran = False
        try:
            _max_repair_attempts = int(
                os.environ.get('SUBAGENT_BRIDGE_MAX_REVISIONS', str(REVISION_CAP_DEFAULT))
            )
        except ValueError:
            _max_repair_attempts = REVISION_CAP_DEFAULT
        _max_repair_attempts = max(0, _max_repair_attempts)

        # #789: names of fitness sidecars changed during the spawn window (empty =
        # clean). Populated by the pre/post hash compare below.
        _integrity_changed: 'list[str]' = []
        _run_stop_reason = ''
        # #1300: set when the strict prompt builder refused to build (see the
        # SystemPromptOverflowError clause below); rides into the result's learnings.
        _system_prompt_overflow_text = ''
        try:
            # #789: hash the fitness sidecars IMMEDIATELY before the spawn — every
            # bridge-own sidecar write (demand fold, exhaustion updates, scorecard
            # recompute on the proposer path) has already happened above, so any
            # post-spawn mismatch is attributable to code run inside the window.
            _integrity_pre = _fitness_sidecar_hashes(STATE_DIR)
            # #955/#966: dump the ACTUAL assembled system prompt (ContextBuilder
            # output + system_context) so the dump faithfully matches what the
            # executor receives — AGENTS.md, charter, and identity all included.
            # Small test doubles from older bridge tests do not implement the
            # private builder; keep their fail-open diagnostic behavior without
            # weakening the production path.
            _build_prompt = getattr(mgr, '_build_subagent_prompt', None)
            _dump_system = (
                _build_prompt()
                if callable(_build_prompt)
                else ('# Immutable operator charter\n\n' + charter_text if charter_text else '')
            )
            dump_spawn_prompts(STATE_DIR, _cycle_id, _dump_system, task)
            # #1300: journal what the cap kept and dropped for THIS spawn, so a
            # dropped section is a ledger row anyone can query, not a journal
            # WARNING nobody reads. Only declared-droppable sections can appear
            # here; a critical one that does not fit raises above instead.
            _prompt_fit = getattr(mgr, 'last_prompt_fit', None)
            if isinstance(_prompt_fit, dict):
                _prompt_fit_rung = _prompt_fit.get('rung')
                append_event(STATE_DIR, {
                    'phase': 'system_prompt', 'cycle_id': _cycle_id,
                    'chars': _prompt_fit.get('chars'), 'cap': _prompt_fit.get('cap'),
                    'rung': _prompt_fit.get('rung'),
                    'shortfall': _prompt_fit.get('shortfall', 0),
                    'occupancy_alert': bool(_prompt_fit.get('occupancy_alert', False)),
                    # #1379: the per-section breakdown on EVERY row, not only
                    # at overflow — a legitimately empty section is 0, not
                    # absent. ``None`` only if the builder recorded nothing
                    # (never a fabricated empty dict).
                    'sections': _prompt_fit.get('sections'),
                    # #1447: the memory-index accounting ALONGSIDE the
                    # aggregate above, never instead of it. `resident_missing`
                    # names the rule entries whose labels stopped matching in
                    # the instance-owned index; a signal that lives only in
                    # the builder's memory cannot be queried afterwards, which
                    # reads exactly like a signal that never fired. `status`
                    # separates missing / empty / unavailable / present, so an
                    # absent memory section is never mistaken for a failed
                    # read. ``None`` only when the builder recorded nothing.
                    'memory_index': _prompt_fit.get('memory_index'),
                    # #1563: catalogue loading/bounding evidence is retained
                    # alongside the global fit record, including named omissions.
                    'skills_catalogue': _prompt_fit.get('skills_catalogue'),
                    'dropped': list(_prompt_fit.get('dropped') or []),
                    'trimmed': list(_prompt_fit.get('trimmed') or []),
                    # #1313: how many chars of declared-droppable AGENTS.md
                    # sections are still standing — the fuse length the
                    # operator would otherwise have to compute by hand.
                    'droppable_reserve_chars': _prompt_fit.get('droppable_reserve_chars'),
                    # #1725: which ADR-022 ontology blocks were absent
                    # (required-file marker) or cut at their per-block cap
                    # this spawn — block-load-time flags, not the rung
                    # ladder's own dropped/trimmed above. Empty list when
                    # the builder did not record either key (older fakes in
                    # bridge tests), never omitted.
                    'missing': list(_prompt_fit.get('missing') or []),
                    'truncated': list(_prompt_fit.get('truncated') or []),
                    **_system_prompt_budget_fields(_prompt_fit),
                })
            msg = await mgr.spawn(
                task=task,
                label=f'selfevo-{goal_id[:8]}',
                origin_channel='system',
                origin_chat_id='self-evolving-agent',
                profile=profile,
                mode_at_start=mode_at_start,
                approval_gate_open=gate_open,
                budget_class=budget_class,
                escalate_on_budget=True,
            )
            print(msg)
            # #1118: capture the fresh task_id NOW, while it is still a live key
            # in mgr._running_tasks (spawn's own done-callback pops it the moment
            # the background task finishes) — this is the only handle bridge.py
            # has back to the telemetry file the subagent will write its raw
            # final answer into (see _executor_reported_outcome below).
            _subagent_task_id = next(iter(mgr._running_tasks), None)
            if _subagent_task_id:
                # D2 (ADR-035 Test Contract, architect resolution #1979):
                # attach the task_id to the running-attempt registration
                # now that it exists (record_attempt_started, before spawn,
                # could not know it yet) -- check_running_for_kill reads it
                # back to fetch the executor's own terminal telemetry
                # status as evidence for a stale registration.
                try:
                    from nanobot.runtime import open_increment as _open_increment_taskid

                    _open_increment_taskid.record_attempt_task_id(STATE_DIR, _cycle_id, _subagent_task_id)
                except Exception:
                    pass

                # #2010 (Codex review of 777ada1a, P1): a proposer-authored
                # candidate is retired here, not right after attempt
                # registration -- a live task_id in mgr._running_tasks is
                # the same "the candidate runs" moment as the planner path's
                # (#2011/#2012), confirmed AFTER prompt construction and
                # mgr.spawn() both succeeded. A prompt-build or spawn
                # failure (SystemPromptOverflowError, spawn raising) never
                # reaches this point, so the request stays live for
                # proposer_candidate_items to re-offer on a later healthy
                # tick. Fail-open: retiring is bookkeeping on top of an
                # attempt that has now genuinely started, never a reason to
                # abort a cycle that already spawned.
                if _matched_candidate and _matched_candidate.get('provenance') == 'proposer':
                    try:
                        from nanobot.runtime import llm_proposer as _llm_proposer_retire

                        _llm_proposer_retire.retire_proposer_request_for_candidate(STATE_DIR, _candidate_id)
                    except Exception:
                        pass
            if mgr._running_tasks:
                try:
                    # Limit subagent execution time to remaining bridge wall allocation.
                    # #1899: anchored to bridge start time so planning does not displace the deadline.
                    _remaining_wall = max(60.0, _bridge_wall_deadline - time.monotonic())
                    await asyncio.wait_for(
                        asyncio.gather(*list(mgr._running_tasks.values()), return_exceptions=True),
                        timeout=_remaining_wall,
                    )
                except asyncio.TimeoutError:
                    print("Subagent execution timed out (wall-clock limit). Cancelling running tasks...")
                    for task_obj in list(mgr._running_tasks.values()):
                        task_obj.cancel()
                    # Allow tasks to process CancelledError and write telemetry
                    await asyncio.gather(*list(mgr._running_tasks.values()), return_exceptions=True)
                    print("All timed-out subagent tasks cancelled.")

            _candidate_max_call_gap_s = getattr(mgr, "last_max_call_gap_s", None)
            _last_call_gap_manager = mgr
            try:
                from nanobot import crash_record as _run_record
                _telem = json.loads((STATE_DIR / 'subagents' / f'{_subagent_task_id}.json').read_text(encoding='utf-8')) if _subagent_task_id else {}
                _run_stop_reason = str(_telem.get('stop_reason') or '') if isinstance(_telem, dict) else ''
                if _run_stop_reason == 'identical_call_loop':
                    _run_record.set_run_metadata(classification='loop_breaker_abort', reason=_run_stop_reason)
                elif _run_stop_reason == 'wall_clock_deadline':
                    _run_record.set_run_metadata(classification='wall_clock_abort', reason=_run_stop_reason)
                elif _run_stop_reason == 'progress_watchdog_timeout':
                    _run_record.set_run_metadata(classification='progress_watchdog_abort', reason=_run_stop_reason)
                    _rollback_reason = 'progress_watchdog_timeout'
            except Exception:
                pass
            # #1280: the handled_ marker is no longer written here unconditionally
            # — see _decide_handled_marker below, after the cycle's commits are
            # counted, so a request whose subagent died on the LLM call is
            # re-offered (bounded) instead of retired with nothing done.
            _executor_llm_error_text = _executor_llm_error(STATE_DIR, _subagent_task_id)
            if _executor_llm_error_text:
                _executor_llm_error_text = (
                    f"model={config.agents.defaults.model}; "
                    f"base_url={getattr(provider, 'api_base', '') or '<provider-default>'}; "
                    f"{_executor_llm_error_text}"
                )
            # D1 (ADR-035 Test Contract, external review finding #1;
            # architect resolution, round 2 2026-09-26): session STATUS
            # decides completeness, not commit count -- and completion is
            # POSITIVE-only. A session is finished ONLY when its own
            # terminal telemetry says the one status production ever
            # writes on success, 'ok'. bounded_stop/blocked/cancelled/
            # error and NO telemetry at all (a dead task_id, or a read
            # failure) are all "not finished" -- read once, here, before
            # the checkpoint-only closing marker (below) or the smoke/
            # gate/integrate path (further down) can act as if a session
            # that never reached a normal completion had actually
            # finished. This replaces the round-1 `_session_errored`
            # check (only `status == 'error'`) plus the checkpoint-gated
            # `_any_checkpoint_commit_since` barrier below it (now
            # removed): the barrier applies to ANY commit the session
            # made -- ordinary, checkpoint or the #666 residual auto-
            # commit -- not only a checkpoint.
            _executor_status = _subagent_own_status(STATE_DIR, _subagent_task_id)
            _session_unfinished = (_executor_status != 'ok')
            latest = TARGET_WORKSPACE / '.nanobot' / 'subagents' / 'latest.json'
            print(latest)

            # Count commits the subagent made on the cycle branch (since pre-spawn
            # SHA). No push here — origin/main only advances once the gate passes.
            if _selfevo_repo.is_dir():
                _git_se = _git_cmd(_selfevo_repo)
                _new_commits = _count_commits_since(_selfevo_repo, _increment_base)
                if _new_commits == 0:
                    print(f'cycle-branch: no new commits on {cycle_branch}')
                # Safety net (#666, unconditional since #717): the subagent may have
                # implemented real changes via edit_file/write_file but finished the
                # turn without running git commit — OR it may have made a real commit
                # and STILL left a new file untracked (e.g. only `git add`-ing some
                # paths). Previously this call was gated behind `_new_commits == 0`,
                # so the latter case skipped auto-commit entirely and the
                # finally-block _restore_to_main() (`git reset --hard && git clean
                # -fd`) discarded the untracked new file outright — greenfield new
                # files from a subagent could never integrate. Call unconditionally;
                # _auto_commit_uncommitted_work() is a no-op (via its own `git status
                # --porcelain` check) on an already-clean tree, so this is safe.
                _auto = _auto_commit_uncommitted_work(
                    _selfevo_repo,
                    cycle_branch,
                    backlog_title=backlog_title,
                    task_snippet=req.get('task_title') or request_id,
                )
                if _auto['excluded']:
                    print(
                        f"auto-commit: excluded {len(_auto['excluded'])} blocked-pattern file(s): "
                        f"{', '.join(_auto['excluded'][:5])}"
                    )
                if _auto['committed']:
                    _auto_committed = True
                    _new_commits = _count_commits_since(_selfevo_repo, _increment_base)
                    print(
                        f"auto-commit: {_auto['files_committed']} file(s) committed on "
                        f'{cycle_branch} (#666)'
                    )
                if _new_commits > 0:
                    cycle_commit_count = _new_commits
                    # ADR-035 keep-work architect addendum (#1942 B2): a cycle
                    # entirely made of checkpoint (and/or residual) commits --
                    # killed and fully resumed inside checkpoints, with no
                    # separate closing commit -- has no real-work evidence for
                    # self_dedup, the edit-budget counter, change_shape
                    # telemetry, or the health activity metric: all four now
                    # exclude artificial commits by pattern, so an
                    # entirely-artificial branch would otherwise vanish from
                    # every one of them once integrated. One empty,
                    # task-titled closing commit maintains the invariant
                    # those readers rely on: an integrated cycle branch
                    # always carries at least one non-artificial commit.
                    # `--allow-empty` because the tree is already clean --
                    # every real file change is already captured by the
                    # checkpoints themselves; this commit is a marker, not a
                    # second copy of the diff.
                    # D1: "the closing commit is created only for a finished
                    # session" -- an unfinished session (any status other
                    # than 'ok', including no telemetry at all) never gets
                    # one, even when every commit so far is artificial.
                    if _all_commits_are_artificial_since(_selfevo_repo, _increment_base) and not _session_unfinished:
                        from nanobot.runtime.commit_markers import (
                            MERGE_TRAILER_CYCLE_KEY, sanitize_trailer_value,
                        )
                        _closing_title = sanitize_trailer_value(req.get('task_title') or 'increment')
                        _closing_subject = f"selfevo: {_closing_title}"[:120]
                        _closing_trailers = [f'{MERGE_TRAILER_CYCLE_KEY}: {sanitize_trailer_value(_cycle_id)}']
                        if req.get('candidate_id'):
                            _closing_trailers.append(f"Selfevo-Demand: {sanitize_trailer_value(req.get('candidate_id'))}")
                        _closing = _sp.run(
                            _git_se + [
                                'commit', '--allow-empty', '-m', _closing_subject,
                                '-m', '\n'.join(_closing_trailers),
                            ],
                            capture_output=True, text=True,
                        )
                        if _closing.returncode == 0:
                            cycle_commit_count = _count_commits_since(_selfevo_repo, _increment_base)
                            print(f'cycle-branch: checkpoint-only branch closed with 1 marker commit ({_closing_subject!r})')
                        else:
                            # D6 (ADR-035 Test Contract, external review
                            # finding #6): "no closing commit created -> no
                            # integration." A branch whose only commits are
                            # artificial (checkpoints/residual) has no
                            # task-subject evidence for the readers that
                            # invariant protects -- integrating it anyway
                            # would be exactly the defect this blocks.
                            _closing_commit_failed = True
                            print(
                                f'cycle-branch: closing-commit creation FAILED '
                                f'({_closing.stderr.strip()[:200]!r}); blocking integration'
                            )
                    # #678 F1/F3: initial changed-file set + violation split, for
                    # logging. This is RECOMPUTED after the repair loop (just before
                    # the gate decision) so the enforced lists reflect every commit,
                    # not only the first — see the recompute below.
                    files_changed, _blocked_pattern_violations, _mutation_violations, _cycle_tier = (
                        _changed_files_and_violations(_selfevo_repo, _increment_base)
                    )
                    _violations = _blocked_pattern_violations + _mutation_violations
                    if _violations:
                        print(f'mutation surfaces: {len(_violations)} violation(s):')
                        for v in _violations:
                            print(f'  ! {v}')
                    else:
                        print(f'mutation surfaces: clean ({len(files_changed)} file(s) changed)')
                    print(f'cycle-branch: {cycle_commit_count} new commit(s) on {cycle_branch}')
                    # #1119: test-weakening check, same recompute point as the
                    # mutation-surface classification above.
                    _test_weakening_blocked, _test_weakening_hard, _test_weakening_soft = (
                        _check_test_weakening(_selfevo_repo, _increment_base)
                    )
                    if _test_weakening_hard:
                        print(f'test-weakening: {len(_test_weakening_hard)} hard signal(s):')
                        for v in _test_weakening_hard:
                            print(f'  ! {v}')
                    if _test_weakening_soft:
                        print(f'test-weakening: {len(_test_weakening_soft)} soft signal(s) recorded (not blocking):')
                        for v in _test_weakening_soft:
                            print(f'  ~ {v}')
            else:
                print(f'cycle-branch: eeebot-self-evolving not found at {_selfevo_repo}')

            # #1280: decide the request's fate now that we know whether the
            # subagent produced anything. A subagent whose LLM call died
            # (`status: error`, "LLM execution failed") with NO commits is a
            # failed cycle: reason `executor_llm_error`, re-offered up to
            # LLM_ERROR_MAX_RETRIES times before the marker retires it. If the
            # subagent had already edited files before the call died, the
            # auto-commit above captured real work and the normal gate decides
            # (cycle 3cbcc1f77d25 on 2026-09-04 integrated exactly that way);
            # the error text still rides along in the result's learnings.
            # #1765: a supplier-side error (gateway outage, not our defect)
            # gets the distinct `llm_supplier_paused` reason instead, and
            # bypasses the retry counter entirely (see _decide_handled_marker)
            # so an outage never burns the request's retry budget.
            _llm_error_class = (
                _classify_llm_error(_executor_llm_error_text)
                if (_executor_llm_error_text and cycle_commit_count == 0) else ''
            )
            if _executor_llm_error_text and cycle_commit_count == 0:
                _rollback_reason = _rollback_reason or (
                    LLM_SUPPLIER_PAUSED_REASON if _llm_error_class == 'paused-supplier'
                    else 'executor_llm_error'
                )
            _handled_disposition = _decide_handled_marker(
                handled_marker, req_path,
                llm_error=bool(_executor_llm_error_text and cycle_commit_count == 0),
                supplier_paused=(_llm_error_class == 'paused-supplier'),
                state_dir=STATE_DIR, retry_key=req.get('retry_key'),
            )
            # Architect resolution 2026-09-25 (ADR-035 rule 3 / ADR-031 rule
            # 2): a supplier-side interruption is not retried or requeued --
            # it becomes the pending open increment the next planning
            # session must resolve (keep/edit/delete), and holds further
            # sessions on a doubling backoff. Any OTHER outcome here (our
            # own defect, or no error at all) is a completed model call and
            # resets that backoff -- proof the supplier is reachable.
            from nanobot.runtime import open_increment as _open_increment_exec

            if _llm_error_class == 'paused-supplier':
                _zero_commit_interruption_persisted = _open_increment_exec.record_supply_interruption(
                    STATE_DIR, _cycle_id,
                    retry_key=req.get('retry_key') or '',
                    plan_text=req.get('task') or '',
                    candidate_id=req.get('candidate_id') or None,
                    selfevo_repo=_selfevo_repo,
                    # ADR-035 keep-work (#1942 B2): the branch this cycle's
                    # checkpoint commits live on, so a later `keep` decision
                    # can resume it instead of branching fresh off main.
                    branch=cycle_branch,
                ).persisted
                # Codex re-check on `bf8f0537` (P1): this zero-commit call
                # site (cycle_commit_count == 0) sits ABOVE the D1 barrier,
                # which only gates cycle_commit_count > 0 -- an unverified
                # write here fell straight through to the normal finishing
                # path below, whose cleanup clears `running` with the
                # interrupted plan durable in neither `pending` nor
                # `running`. `_decide_handled_marker` above never writes a
                # marker for `supplier_paused` (its own docstring), so
                # there is nothing to undo -- abort here, same
                # no-bookkeeping shape as every other unverified-persist
                # barrier, so the next tick's kill-check retries.
                if not _zero_commit_interruption_persisted:
                    print(
                        'zero-commit supply interruption record failed to persist; '
                        'not marking cycle finished, retrying next tick'
                    )
                    _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
                    return {'status': 0}
            else:
                _open_increment_exec.record_model_call_completed(STATE_DIR)

            # D1 (ADR-035 Test Contract, external review finding #1;
            # architect resolution, round 2 2026-09-26): an UNFINISHED
            # session with ANY commit -- ordinary, checkpoint, or the #666
            # residual auto-commit -- gets its own classification,
            # independent of the zero-commit one above. Gated on
            # `_session_unfinished and cycle_commit_count > 0`, never on
            # checkpoint presence: the round-1 `_any_checkpoint_commit_since`
            # gate let an unfinished session with only ORDINARY commits (or
            # only the #666 auto-commit) bypass this entirely and reach the
            # normal smoke/gate/integrate path below, exactly the gap the
            # external re-check reopened. This DOES supersede the
            # #1280/#1281 contract for a dead-LLM-call auto-commit
            # (previously: still integrates through the normal gate) --
            # completion is positive-only now, so that case also becomes an
            # interrupted open increment; see
            # ``test_edit_then_dead_llm_becomes_interrupted_supply`` (was
            # ``..._still_integrates_via_auto_commit_and_is_countable``).
            # `_executor_llm_error_text` is narrowly gated on the literal
            # "LLM execution failed" text -- when the status is anything
            # other than 'error' (or the text is otherwise empty), the
            # placeholder names the ACTUAL status so the classifier's
            # (conservative, positive-match-only) default of 'failed' ->
            # interrupted_defect is what a bounded_stop/blocked/cancelled/
            # missing-telemetry session gets, never a manufactured supply
            # classification it never earned.
            _unfinished_error_class = (
                _classify_llm_error(
                    _executor_llm_error_text
                    or f'(status: {_executor_status or "missing"}, no LLM-call text recorded)'
                )
                if (_session_unfinished and cycle_commit_count > 0) else ''
            )
            _unfinished_interruption_persisted = True
            if _unfinished_error_class == 'paused-supplier':
                _unfinished_interruption_persisted = _open_increment_exec.record_supply_interruption(
                    STATE_DIR, _cycle_id,
                    retry_key=req.get('retry_key') or '',
                    plan_text=req.get('task') or '',
                    candidate_id=req.get('candidate_id') or None,
                    selfevo_repo=_selfevo_repo,
                    branch=cycle_branch,
                ).persisted
            elif _unfinished_error_class == 'failed':
                _unfinished_interruption_persisted = _open_increment_exec.record_defect_interruption(
                    STATE_DIR, _cycle_id,
                    retry_key=req.get('retry_key') or '',
                    plan_text=req.get('task') or '',
                    candidate_id=req.get('candidate_id') or None,
                    branch=cycle_branch,
                ).persisted

            if _closing_commit_failed:
                # D6 (ADR-035 Test Contract, external review finding #6):
                # "no closing commit created -> no integration." Stop here,
                # same shape as D1 below -- never reach smoke/repair/gate.
                # The branch (all-artificial commits, no closing marker) is
                # retained for forensics, main is left untouched.
                _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
                handled_marker.write_text(str(req_path), encoding='utf-8')
                _write_bridge_completed_result(
                    state_dir=STATE_DIR, req=req, request_id=request_id,
                    cycle_id=req.get('cycle_id') or '', goal_id=goal_id,
                    files_changed=files_changed, commits_pushed=0, result_status='blocked',
                    backlog_title=backlog_title,
                    key_learnings=[
                        f'The required closing commit failed to be created; {cycle_branch} kept '
                        'for forensics, main left unchanged.'
                    ],
                    rollback={
                        'integrated': False, 'cycle_branch': cycle_branch,
                        'main_sha_before': main_sha_before, 'main_sha_after': main_sha_before,
                        'reason': 'closing_commit_failed',
                    },
                )
                _v, _vr = _derive_cycle_verdict('failed', 'closing_commit_failed')
                record_cycle_outcome(
                    STATE_DIR, _cycle_id, 'failed', 'closing_commit_failed', files_changed, cycle_branch,
                    verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                    real_result=_real_result_ledger_inputs({'result_status': 'blocked', 'status': 'blocked', 'materialized_from': 'bridge_llm_execution'}),
                    retry_key=req.get('retry_key') or None,
                )
                _tag_cycle_post(_selfevo_repo, _cycle_id, 'failed', main_sha_before)
                return {'status': 0}

            if _session_unfinished and cycle_commit_count > 0:
                # D1 (round 2, architect resolution 2026-09-26): "a session
                # is finished ONLY if its terminal telemetry has a normal
                # status (ok/completed) ... bounded_stop, blocked,
                # cancelled, error and missing telemetry all mean NOT
                # finished. The barrier applies to ANY commits of the
                # session: ordinary commits, checkpoints and the residual
                # auto-commit." Stop here -- never reach the smoke/repair/
                # gate/integrate path below. The branch (with whatever
                # commits it holds) is retained for forensics/resume, main
                # is left untouched; the pending open increment set just
                # above (supply or defect) is the next session's first item.
                #
                # Codex review of 22e1aeb8, P1 (architect resolution
                # 2026-09-27): if that interruption record failed to
                # verifiably persist, marking this cycle "finished" here
                # (handled marker, terminal ledger row) would retire the
                # request forever with NO durable record of the
                # interrupted attempt anywhere -- the work is silently
                # lost, not merely delayed. Stop before finishing, same
                # shape as N4's registration-failure block: no handled
                # marker, so the next tick's own kill-check naturally
                # retries this exact stale registration.
                if not _unfinished_interruption_persisted:
                    print(
                        'open-increment interruption record failed to persist; '
                        'not marking cycle finished, retrying next tick'
                    )
                    _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
                    return {'status': 0}
                _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
                handled_marker.write_text(str(req_path), encoding='utf-8')
                _unfinished_reason = (
                    LLM_SUPPLIER_PAUSED_REASON if _unfinished_error_class == 'paused-supplier'
                    else 'interrupted_defect'
                )
                _write_bridge_completed_result(
                    state_dir=STATE_DIR, req=req, request_id=request_id,
                    cycle_id=req.get('cycle_id') or '', goal_id=goal_id,
                    files_changed=files_changed, commits_pushed=0, result_status='blocked',
                    backlog_title=backlog_title,
                    key_learnings=[
                        f"Executor session did not finish (status={_executor_status or 'missing'}, "
                        f'{_unfinished_reason}) with {cycle_commit_count} commit(s) on the branch; '
                        f'{cycle_branch} kept for forensics/resume, main left unchanged.'
                    ],
                    rollback={
                        'integrated': False, 'cycle_branch': cycle_branch,
                        'main_sha_before': main_sha_before, 'main_sha_after': main_sha_before,
                        'reason': _unfinished_reason,
                    },
                )
                _v, _vr = _derive_cycle_verdict('failed', _unfinished_reason)
                record_cycle_outcome(
                    STATE_DIR, _cycle_id, 'failed', _unfinished_reason, files_changed, cycle_branch,
                    verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                    executor_llm_error=True,
                    real_result=_real_result_ledger_inputs({'result_status': 'blocked', 'status': 'blocked', 'materialized_from': 'bridge_llm_execution'}),
                    llm_error_classification=(
                        {'class': _unfinished_error_class, 'raw_error': _executor_llm_error_text[:400]}
                        if _executor_llm_error_text else None
                    ),
                    retry_key=req.get('retry_key') or None,
                )
                _tag_cycle_post(_selfevo_repo, _cycle_id, 'failed', main_sha_before)
                return {'status': 0}

            if _bridge_checkpoint_enabled and _executor_status == 'ok':
                _bridge_cycle_phase_heads['post_execution'] = _complete_bridge_checkpoint_phase(
                    STATE_DIR, _bridge_cycle_owner_id, cycle_id=_cycle_id,
                    branch=cycle_branch, base_sha=main_sha_before,
                    head_sha=_post_execution_admitted_head, phase='post_execution',
                    repo_root=_selfevo_repo,
                )

            # ── Closed-loop repair cycle (issue #526) ────────────────────────────
            # After the first commit, run smoke tests. If they fail, spawn a repair
            # subagent with the traceback injected, retrying up to the revision cap.
            # Repairs commit to the SAME cycle branch — the gate (and any resulting
            # integration to main) happens exactly once, after this loop ends.
            # Inspired by Darwin Mode LEARNINGS.md §1: closed-loop repair → 2× improvement.
            # R12: bounded revisions — cap configurable (default 3), never unbounded.
            if cycle_commit_count > 0 and _selfevo_repo.is_dir():
                _smoke_ran = True
                # #686: files_changed here reflects the initial commit(s) computed
                # above (lines ~1199-1218) — the bounded gate selects tests from it.
                _smoke_passed, _smoke_output = _run_smoke_tests_with_shrink_guard(
                    _selfevo_repo, _baseline_test_count, changed_files=files_changed,
                    baseline_test_names=_baseline_test_names,
                )
                print(f'smoke: {"PASS" if _smoke_passed else "FAIL"}')
                while not _smoke_passed and _repair_attempts < _max_repair_attempts:
                    from nanobot.runtime.session_clock import repair_wait_budget_secs
                    _repair_wait = repair_wait_budget_secs(
                        _bridge_wall_deadline,
                        max_wait_secs=1200.0,
                        clock=time.monotonic,
                    )
                    if _repair_wait is None:
                        append_event(STATE_DIR, {
                            'phase': 'repair_skipped_no_budget',
                            'cycle_id': _cycle_id,
                            'reason': 'repair_skipped_no_budget',
                            'repair_attempt': _repair_attempts + 1,
                        })
                        print('repair_skipped_no_budget: insufficient shared wall budget after final reserve')
                        break
                    _repair_attempts += 1
                    print(f'smoke: FAIL — spawning repair turn {_repair_attempts}/{_max_repair_attempts}')
                    # Build repair prompt with traceback injected
                    _repair_prompt = build_task(
                        req, '', report_source,
                        state_dir=STATE_DIR,
                        repair_context=_smoke_output,
                        declared_tool_names=EXECUTOR_TOOL_NAMES,
                    )
                    # Spawn repair subagent
                    from nanobot.agent.subagent import SubagentManager as _SM2
                    _repair_cfg = config
                    _repair_provider = _make_provider(_repair_cfg)
                    _repair_mgr = _SM2(
                        provider=_repair_provider,
                        workspace=_selfevo_repo,  # #718: repair turn also writes to the committed repo
                        bus=bus,
                        model=_repair_cfg.agents.defaults.model,
                        web_search_config=_repair_cfg.tools.web.search,
                        web_proxy=_repair_cfg.tools.web.proxy,
                        web_tools_enabled=False,
                        exec_config=_repair_cfg.tools.exec,
                        subagent_config=_repair_cfg.tools.subagent,
                        restrict_to_workspace=False,
                        denied_paths=_denied_sidecar_paths,
                        max_running=_repair_cfg.tools.subagent.max_running,
                        # #906: same operator-preset override as the main spawn above.
                        max_iterations=resolve_max_tool_iterations(_repair_cfg.agents.defaults.max_tool_iterations),
                        # #1725: same block loader as the main spawn above —
                        # no post-fit system_context tail for the repair turn either.
                        release_root=RELEASE_ROOT,
                        skill_fitness_state_dir=STATE_DIR,
                        skill_fitness_repo=_selfevo_repo,
                        skill_fitness_cycle_id=_cycle_id,
                        skill_fitness_cycle_base_sha=main_sha_before,
                        excluded_skill_names=_LOOP_EXCLUDED_SKILLS,
                        telemetry_component="executor",
                        # ADR-035 keep-work (#1942 B2): the repair turn also
                        # writes to the committed cycle-branch repo -- same
                        # per-step checkpointing as the main executor spawn.
                        checkpoint_commits=True,
                        # D3 (ADR-035 Test Contract): same binding as the
                        # main executor spawn above.
                        expected_cycle_branch=cycle_branch,
                        wall_deadline=_bridge_wall_deadline,
                    )
                    # #2024: fold the gap of the manager this repair REPLACES
                    # (the primary, or the previous repair) before losing the
                    # reference -- it has finished its spawn/wait by now. A
                    # freshly constructed manager has measured nothing yet
                    # (SubagentManager.__init__ sets None; the value appears
                    # only while it runs). The last manager is folded at
                    # finalization via _last_call_gap_manager.
                    _replaced_gap = getattr(_last_call_gap_manager, "last_max_call_gap_s", None)
                    if _replaced_gap is not None:
                        _candidate_max_call_gap_s = max(
                            gap for gap in (_candidate_max_call_gap_s, _replaced_gap)
                            if gap is not None
                        )
                    _last_call_gap_manager = _repair_mgr
                    _repair_tip_before = _current_tip_sha(_selfevo_repo)

                    await _repair_mgr.spawn(
                        task=_repair_prompt,
                        task_id=f'selfevo-repair-{_repair_attempts}',
                    )
                    # #1546: capture NOW, same reason as #1118 above — the key
                    # is live in _repair_mgr._running_tasks only until this
                    # spawn's own done-callback pops it.
                    _repair_spawn_id = next(iter(_repair_mgr._running_tasks), None)
                    if _repair_spawn_id:
                        _repair_task_ids.append(_repair_spawn_id)
                    # Prompt construction/provider setup may consume meaningful
                    # wall time after the first budget check. Recompute at the
                    # await boundary so a stale positive timeout cannot burn the
                    # finalization reserve while the manager's pre-call guard
                    # would reject its first model request.
                    _repair_wait = repair_wait_budget_secs(
                        _bridge_wall_deadline,
                        max_wait_secs=1200.0,
                        clock=time.monotonic,
                    )
                    if _repair_wait is None:
                        _cancelled_ids = list(_repair_mgr._running_tasks)
                        for _repair_task in list(_repair_mgr._running_tasks.values()):
                            _repair_task.cancel()
                        await asyncio.gather(
                            *list(_repair_mgr._running_tasks.values()),
                            return_exceptions=True,
                        )
                        # A task cancelled before its first event-loop step never
                        # enters _run_subagent's CancelledError handler; update
                        # spawn's existing record while preserving its task and
                        # correlation metadata.
                        for _task_id in _cancelled_ids:
                            telemetry_path = _repair_mgr._telemetry_dir / f'{_task_id}.json'
                            try:
                                with telemetry_path.open('r', encoding='utf-8') as fh:
                                    payload = json.load(fh)
                            except (OSError, ValueError):
                                payload = None
                            if not isinstance(payload, dict):
                                # Defensive fallback for a missing/corrupt
                                # record; normally spawn has already persisted it.
                                payload = _repair_mgr._build_subagent_telemetry_payload(
                                    task_id=_task_id,
                                    task=_repair_prompt,
                                    label='repair',
                                    started_at=_repair_mgr._read_subagent_started_at(_task_id) or _repair_mgr._utc_now(),
                                    finished_at=None,
                                    status='running',
                                    summary=None,
                                    result=None,
                                    origin={
                                        'channel': 'self-evolving',
                                        'chat_id': _cycle_id,
                                        'session_key': None,
                                    },
                                    session_key=None,
                                )
                            payload.update({
                                'finished_at': _repair_mgr._utc_now(),
                                'status': 'cancelled',
                                'summary': 'Repair skipped before execution: insufficient wall-clock budget.',
                                'result': 'Repair skipped before execution: insufficient wall-clock budget.',
                                'stop_reason': 'repair_skipped_no_budget',
                            })
                            _repair_mgr._write_subagent_telemetry(_task_id, payload)
                        append_event(STATE_DIR, {
                            'phase': 'repair_skipped_no_budget',
                            'cycle_id': _cycle_id,
                            'reason': 'repair_skipped_no_budget_before_wait',
                            'repair_attempt': _repair_attempts,
                        })
                        print('repair_skipped_no_budget: pre-await work consumed model-call budget')
                        _repair_attempts -= 1
                        break
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*list(_repair_mgr._running_tasks.values()), return_exceptions=True),
                            timeout=_repair_wait,
                        )
                    except asyncio.TimeoutError:
                        print(f'repair turn {_repair_attempts} timed out')
                        # Codex review of 777ada1a
                        # (nanobot/runtime/bridge.py:5636), P2 (architect
                        # resolution 2026-09-26): a timeout never set
                        # `_repair_unfinished_status` -- the ONLY signal
                        # the barrier below reads to route an unfinished
                        # repair through record_supply_interruption/
                        # record_defect_interruption (creating a resumable
                        # pending open increment). A repair that commits
                        # real work and then hits the wall-clock timeout
                        # instead of finishing with a bad status fell
                        # through to a bookkeeping-free "kept for
                        # forensics" limbo -- same risk class as a non-ok
                        # status, gated the same way: only when the repair
                        # actually changed the branch.
                        _repair_timeout_new = _count_commits_since(_selfevo_repo, _increment_base)
                        _repair_timeout_added_commits = _repair_timeout_new > cycle_commit_count
                        if _repair_timeout_added_commits:
                            cycle_commit_count = _repair_timeout_new
                        _repair_timeout_tip_after = _current_tip_sha(_selfevo_repo)
                        _repair_timeout_tip_verified_unchanged = (
                            bool(_repair_tip_before) and bool(_repair_timeout_tip_after)
                            and _repair_tip_before == _repair_timeout_tip_after
                        )
                        _repair_timeout_changed = (
                            _repair_timeout_added_commits or not _repair_timeout_tip_verified_unchanged
                        )
                        if _repair_timeout_changed:
                            _repair_unfinished_status = 'timeout'
                            _repair_unfinished_task_id = _repair_spawn_id
                            print(
                                f'repair turn {_repair_attempts}: unfinished (timed out with branch '
                                'changes); cycle will be treated as interrupted'
                            )
                        break
                    # Merge repair-turn read receipts into the primary harness-owned
                    # accumulator; persistence still happens only after integration.
                    mgr._skill_reads_this_cycle.extend(_repair_mgr._skill_reads_this_cycle)
                    # Recount commits after repair — still relative to pre-spawn SHA,
                    # still on the same cycle branch (no push yet).
                    _repair_new = _count_commits_since(_selfevo_repo, _increment_base)
                    _repair_added_commits = _repair_new > cycle_commit_count
                    if _repair_added_commits:
                        print(f'cycle-branch: {_repair_new - cycle_commit_count} additional commit(s) (repair {_repair_attempts})')
                        cycle_commit_count = _repair_new
                    # Round 4 external re-check, item P1-b (architect
                    # resolution 2026-09-26): `git commit --amend` moves
                    # the branch tip WITHOUT growing the commit count --
                    # invisible to `_repair_added_commits` alone. Any tip
                    # change at all is "the repair turn touched the
                    # branch", whether by amend or by a fresh commit.
                    #
                    # Round 5 external re-check, item N1 (architect
                    # resolution 2026-09-26): `_current_tip_sha` returns
                    # `''` on a git failure or exception -- the OLD
                    # comparison required BOTH reads truthy before calling
                    # them different, so a single failed read read as
                    # "unchanged", the exact same result as a genuinely
                    # no-op repair. An unavailable snapshot is UNVERIFIABLE,
                    # not a proof of no change: default to "changed" (block
                    # a non-ok repair) unless both reads succeeded AND
                    # agree.
                    _repair_tip_after = _current_tip_sha(_selfevo_repo)
                    _repair_tip_verified_unchanged = (
                        bool(_repair_tip_before) and bool(_repair_tip_after)
                        and _repair_tip_before == _repair_tip_after
                    )
                    _repair_tip_changed = not _repair_tip_verified_unchanged
                    _repair_changed = _repair_added_commits or _repair_tip_changed
                    if _repair_tip_changed and not _repair_added_commits:
                        print(
                            f'cycle-branch: tip changed or unverifiable (repair {_repair_attempts}), '
                            'commit count unchanged'
                        )
                    # Round 3 external re-check, item 1 (architect
                    # resolution 2026-09-26): the repair spawn's OWN
                    # terminal telemetry must say 'ok', same positive-only
                    # completion rule as the primary executor -- a repair
                    # turn that commits a real (partial) fix and then ends
                    # in 'error'/'bounded_stop'/'cancelled'/no telemetry is
                    # not a finished session, however smoke reads after it.
                    # Gated on the repair having actually CHANGED the
                    # branch (a new commit OR an amended tip, item P1-b
                    # above) -- a repair attempt that touched nothing (a
                    # citation-only non-'ok' turn, e.g.) leaves the
                    # cycle's real work exactly as the ALREADY-checked
                    # primary executor left it, so its own bad status
                    # carries no risk to block on.
                    # Stop retrying immediately (no point repairing further
                    # on an unfinished turn) -- the barrier after this loop
                    # blocks the whole cycle from integrating.
                    _repair_status = _subagent_own_status(STATE_DIR, _repair_spawn_id) if _repair_spawn_id else ''
                    if _repair_changed and _repair_status != 'ok':
                        _repair_unfinished_status = _repair_status
                        _repair_unfinished_task_id = _repair_spawn_id
                        print(
                            f"repair turn {_repair_attempts}: unfinished "
                            f"(status={_repair_status or 'missing'!r}); cycle will be treated as interrupted"
                        )
                        break
                    # #686: recompute the changed-file set before EVERY gate re-run,
                    # not just once — a repair turn can add/rename files, and the
                    # bounded gate must select tests against the CURRENT diff, the
                    # same "recompute after repair" discipline #678 F1/F3 applies to
                    # the mutation-surface check. On git failure this keeps the
                    # last-known files_changed rather than gating on an empty set.
                    _rc_files, _rc_blocked, _rc_mut, _rc_tier = _changed_files_and_violations(
                        _selfevo_repo, _increment_base,
                    )
                    if _rc_files or _rc_blocked or _rc_mut:
                        files_changed, _blocked_pattern_violations, _mutation_violations = (
                            _rc_files, _rc_blocked, _rc_mut
                        )
                        _cycle_tier = _rc_tier  # #812: tier follows the repaired diff
                    # #1119: re-run the test-weakening detector on every repair
                    # retry too, against the CURRENT diff — a repair turn MAY fix
                    # (or introduce) a weakening; either way this reflects the
                    # latest state, same discipline as the mutation-surface recompute.
                    _test_weakening_blocked, _test_weakening_hard, _test_weakening_soft = (
                        _check_test_weakening(_selfevo_repo, _increment_base)
                    )
                    # Re-run smoke tests after repair. Re-applying the shrink guard
                    # on every retry (not just the first check) closes the path
                    # where a repair turn iteratively deletes/weakens tests to make
                    # the suite pass (#678 F2).
                    _smoke_passed, _smoke_output = _run_smoke_tests_with_shrink_guard(
                        _selfevo_repo, _baseline_test_count, changed_files=files_changed,
                        baseline_test_names=_baseline_test_names,
                    )
                    print(f'smoke (after repair {_repair_attempts}): {"PASS" if _smoke_passed else "FAIL"}')

            if _repair_unfinished_status is not None:
                # Round 3 external re-check, item 1 (architect resolution
                # 2026-09-26): the repair session's own commits (and, by
                # extension, the whole cycle -- nothing here distinguishes
                # "repair's commits" from "primary's commits" once they
                # share a branch) integrate only if the repair session
                # itself finished. Same barrier shape as the primary
                # executor's own unfinished-session block above, keyed on
                # the repair spawn's telemetry instead -- never reaches
                # smoke/gate/integrate below.
                _repair_error_text = _executor_llm_error(STATE_DIR, _repair_unfinished_task_id)
                _repair_error_class = _classify_llm_error(
                    _repair_error_text
                    or f'(status: {_repair_unfinished_status or "missing"}, no LLM-call text recorded)'
                )
                if _repair_error_class == 'paused-supplier':
                    _repair_interruption_persisted = _open_increment_exec.record_supply_interruption(
                        STATE_DIR, _cycle_id,
                        retry_key=req.get('retry_key') or '',
                        plan_text=req.get('task') or '',
                        candidate_id=req.get('candidate_id') or None,
                        selfevo_repo=_selfevo_repo,
                        branch=cycle_branch,
                    ).persisted
                else:
                    _repair_interruption_persisted = _open_increment_exec.record_defect_interruption(
                        STATE_DIR, _cycle_id,
                        retry_key=req.get('retry_key') or '',
                        plan_text=req.get('task') or '',
                        candidate_id=req.get('candidate_id') or None,
                        branch=cycle_branch,
                    ).persisted

                # Codex review of 22e1aeb8, P1 (architect resolution
                # 2026-09-27): same "verify before finishing" fix as the
                # primary D1 barrier just above -- see its comment for
                # the full rationale.
                if not _repair_interruption_persisted:
                    print(
                        'open-increment interruption record failed to persist (repair barrier); '
                        'not marking cycle finished, retrying next tick'
                    )
                    _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
                    return {'status': 0}
                _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
                handled_marker.write_text(str(req_path), encoding='utf-8')
                _repair_unfinished_reason = (
                    LLM_SUPPLIER_PAUSED_REASON if _repair_error_class == 'paused-supplier'
                    else 'interrupted_defect'
                )
                _write_bridge_completed_result(
                    state_dir=STATE_DIR, req=req, request_id=request_id,
                    cycle_id=req.get('cycle_id') or '', goal_id=goal_id,
                    files_changed=files_changed, commits_pushed=0, result_status='blocked',
                    backlog_title=backlog_title,
                    key_learnings=[
                        f"Repair session did not finish (status={_repair_unfinished_status or 'missing'}, "
                        f'{_repair_unfinished_reason}) with {cycle_commit_count} commit(s) on the branch; '
                        f'{cycle_branch} kept for forensics/resume, main left unchanged.'
                    ],
                    rollback={
                        'integrated': False, 'cycle_branch': cycle_branch,
                        'main_sha_before': main_sha_before, 'main_sha_after': main_sha_before,
                        'reason': _repair_unfinished_reason,
                    },
                )
                _v, _vr = _derive_cycle_verdict('failed', _repair_unfinished_reason)
                record_cycle_outcome(
                    STATE_DIR, _cycle_id, 'failed', _repair_unfinished_reason, files_changed, cycle_branch,
                    verdict=_v, verdict_reason=_vr, lane=req.get('lane') or None,
                    executor_llm_error=True,
                    real_result=_real_result_ledger_inputs({'result_status': 'blocked', 'status': 'blocked', 'materialized_from': 'bridge_llm_execution'}),
                    llm_error_classification=(
                        {'class': _repair_error_class, 'raw_error': _repair_error_text[:400]}
                        if _repair_error_text else None
                    ),
                    retry_key=req.get('retry_key') or None,
                )
                _tag_cycle_post(_selfevo_repo, _cycle_id, 'failed', main_sha_before)
                return {'status': 0}
            # #1546: the citation scan (see _read_executor_result/_record_lesson_citations
            # far below) must read whichever spawn's answer is actually authoritative for
            # this cycle, not always the primary. `_subagent_task_id` above stays fixed to
            # the primary spawn for its existing consumers (crash_record classification,
            # _executor_llm_error) — this is a separate resolution, citation-only, so none
            # of those other reads change behaviour.
            _citation_subagent_task_id = _authoritative_subagent_task_id(
                STATE_DIR, _subagent_task_id, _repair_task_ids,
            )
            # ─────────────────────────────────────────────────────────────────────

            # #678 F1/F3: recompute the changed-file set and violation split across
            # ALL commits (initial + every repair turn) right before the gate
            # decides. Without this, a repair subagent editing core nanobot/,
            # .github/workflows, bridge.py, or committing a secret-shaped file would
            # slip past the surface/blocked-pattern check, which was computed only
            # from the FIRST commit above. files_changed also becomes the final set
            # used downstream (backlog-done message, structured lesson).
            if cycle_commit_count > 0 and _selfevo_repo.is_dir():
                _fc, _bpv, _mv, _tier = _changed_files_and_violations(_selfevo_repo, _increment_base)
                if _fc or _bpv or _mv:
                    files_changed, _blocked_pattern_violations, _mutation_violations = _fc, _bpv, _mv
                    _cycle_tier = _tier  # #812: tier reflects the full commit set at gate time
                # #1119: final pre-gate recompute of the test-weakening verdict,
                # against the full commit set (initial + every repair turn) —
                # mirrors the mutation-surface final recompute directly above.
                _test_weakening_blocked, _test_weakening_hard, _test_weakening_soft = (
                    _check_test_weakening(_selfevo_repo, _increment_base)
                )
                if _test_weakening_soft:
                    # Soft signals never block (v1 policy, issue #1119 non-goals) —
                    # recorded as a ledger event only, for future tightening.
                    append_event(
                        STATE_DIR,
                        {
                            'phase': 'test_weakening',
                            'cycle_id': _cycle_id,
                            'soft_signals': _test_weakening_soft,
                        },
                    )

            if _bridge_checkpoint_enabled and _smoke_ran and _smoke_passed:
                _smoke_head = _current_tip_sha(_selfevo_repo)
                _begin_bridge_checkpoint_phase(
                    STATE_DIR, _bridge_cycle_owner_id, cycle_id=_cycle_id,
                    branch=cycle_branch, base_sha=main_sha_before,
                    head_sha=_smoke_head, phase='smoke_gate',
                    repo_root=_selfevo_repo,
                )
                _bridge_cycle_phase_heads['smoke_gate'] = _complete_bridge_checkpoint_phase(
                    STATE_DIR, _bridge_cycle_owner_id, cycle_id=_cycle_id,
                    branch=cycle_branch, base_sha=main_sha_before,
                    head_sha=_smoke_head, phase='smoke_gate',
                    repo_root=_selfevo_repo,
                    smoke_gate_result={'passed': True, 'tested_head': _smoke_head},
                )

            # ── #1456: in-flight prevented writes to fitness sidecars ───────────
            _prevented_attempts = list(getattr(mgr, "prevented_access_attempts", []))
            if "_repair_mgr" in locals():
                _prevented_attempts.extend(getattr(_repair_mgr, "prevented_access_attempts", []))
            if _prevented_attempts:
                print(
                    f'integrity: in-flight fitness sidecar access prevented: '
                    f'{", ".join(_prevented_attempts)} (#1456)'
                )
                append_event(
                    STATE_DIR,
                    {
                        'phase': 'integrity',
                        'reason': 'sidecar_write_prevented',
                        'cycle_id': _cycle_id,
                        'files': _prevented_attempts,
                    },
                )
                _rollback_reason = 'fitness_sidecar_tamper'

            # ── #789: spawn-boundary fitness-sidecar tamper detection ────────────
            # Re-hash AFTER the subagent (and any repair turns) finished, BEFORE
            # the gate verdict is recorded. A mismatch is detected + recorded, not
            # restored (state may have legit concurrent writers; restore/rollback
            # is documented follow-up hardening) — the gate still runs, but the
            # ledger and the cycle's key_learnings carry the incident.
            _integrity_post = _fitness_sidecar_hashes(STATE_DIR)
            _integrity_changed = [
                rel for rel in _FITNESS_SIDECARS
                if _integrity_pre.get(rel) != _integrity_post.get(rel)
            ]
            if _integrity_changed:
                print(
                    f'integrity: fitness sidecar(s) written during spawn window: '
                    f'{", ".join(_integrity_changed)} (#789)'
                )
                append_event(
                    STATE_DIR,
                    {
                        'phase': 'integrity',
                        'reason': 'sidecar_write_during_spawn',
                        'cycle_id': _cycle_id,
                        'files': _integrity_changed,
                    },
                )
                # #1456: detection is an integration gate, not merely an
                # observability warning. The changed paths are names only;
                # payloads never enter the durable reason.
                _rollback_reason = 'fitness_sidecar_tamper'
            # #1852: a tamper this same bridge invocation's planning session
            # already detected and journalled (in ITS OWN spawn window,
            # which closes before this window's `_integrity_pre` above is
            # even taken, so a mismatch there is invisible to THIS
            # comparison -- both sides already reflect it) must still fail
            # this cycle. The planning session already wrote its own
            # `phase: integrity` row; nothing is re-journalled here.
            elif _planning_result.get('tampered_files'):
                print(
                    f'integrity: refusing integration -- fitness sidecar(s) tampered during this '
                    f'cycle\'s planning spawn window: {", ".join(_planning_result["tampered_files"])} (#789/#1852)'
                )
                _rollback_reason = 'fitness_sidecar_tamper'
                # Below, the gate-decision chain blocks integration on
                # `elif _integrity_changed:` truthiness specifically (not on
                # `_rollback_reason`) -- populate it with the SAME files the
                # planning session already journalled its own `phase:
                # integrity` row for, so key_learnings names them too,
                # without a second ledger row (see comment above).
                _integrity_changed = list(_planning_result['tampered_files'])

            # ── #846: out-of-band origin/main push detection ─────────────────────
            # Positive-only, fail-open (see _detect_out_of_band_main). The loop is
            # serial (one timer, lock at ~1228), so within this cycle origin/main
            # must not move except via THIS cycle's own _integrate_cycle_to_main
            # below — any other movement means a subagent (or something) pushed
            # directly to main, bypassing the smoke/deny-set gate entirely.
            # #877: compares against _origin_main_observed (the real origin/main
            # seen at setup), NOT main_sha_before — those two differ whenever a
            # line switch happened, and comparing against the switched-to
            # ancestor would always misfire as a false out-of-band drift.
            _main_drift = _detect_out_of_band_main(_selfevo_repo, _origin_main_observed) if _selfevo_repo.is_dir() else ''
            if _main_drift:
                print(f'integrity: origin/main moved out-of-band {main_sha_before[:12]}->{_main_drift[:12]} — a push bypassed the gate (#846)')
                append_event(
                    STATE_DIR,
                    {
                        'phase': 'integrity',
                        'reason': 'out_of_band_main_push',
                        'cycle_id': _cycle_id,
                        'main_sha_before': main_sha_before,
                        'main_sha_observed': _main_drift,
                    },
                )

            # ── Gate decision: integrate to main ONLY on green (R12-R15) ─────────
            if cycle_commit_count > 0:
                if _blocked_pattern_violations:
                    # #678 F3: a secret-shaped/blocked filename has precedence
                    # over other integrity failures so potential disclosure is
                    # never masked by a secondary reason.
                    _rollback_reason = 'blocked_file_present'
                    print(
                        f'blocked-pattern check: {len(_blocked_pattern_violations)} blocked '
                        f'file(s) present — {cycle_branch} kept for forensics, main left unchanged (#678 F3)'
                    )
                    record_gate_decision(
                        STATE_DIR, _cycle_id, False, _rollback_reason, _blocked_pattern_violations,
                    )
                elif _integrity_changed:
                    _rollback_reason = 'fitness_sidecar_tamper'
                    print(
                        f'integrity: refusing integration after fitness sidecar mismatch: '
                        f'{", ".join(_integrity_changed)} (#1456)'
                    )
                    record_gate_decision(
                        STATE_DIR, _cycle_id, False, _rollback_reason, _integrity_changed,
                    )
                elif _mutation_violations:
                    # #678 F1: mutation-surface violations were previously print-only
                    # while integration was decided solely by the smoke gate. Now a
                    # hard block — same shape as the gate_failed branch below.
                    _rollback_reason = 'mutation_surface_violation'
                    print(
                        f'mutation surfaces: {len(_mutation_violations)} violation(s) — '
                        f'{cycle_branch} kept for forensics, main left unchanged (#678 F1)'
                    )
                    record_gate_decision(
                        STATE_DIR, _cycle_id, False, _rollback_reason, _mutation_violations,
                    )
                elif _test_weakening_blocked:
                    # #1119: a hard test-weakening signal (existing test file
                    # deleted alongside non-test changes, net loss of
                    # assert/pytest.raises in an existing test file, or a
                    # skip/xfail marker newly added to a previously-passing
                    # test) is a hard block — same placement/severity as the
                    # mutation-surface check directly above, and BEFORE the
                    # smoke gate is ever consulted (a weakened test could
                    # otherwise make smoke pass green).
                    _rollback_reason = 'test_weakening'
                    print(
                        f'test-weakening: {len(_test_weakening_hard)} hard signal(s) — '
                        f'{cycle_branch} kept for forensics, main left unchanged (#1119)'
                    )
                    record_gate_decision(
                        STATE_DIR, _cycle_id, False, _rollback_reason, _test_weakening_hard,
                    )
                elif _cycle_tier == 'runtime':
                    # #812: runtime-slice cycle. Surface is clean and includes at least
                    # one operator-approved nanobot/runtime slice module. STRICTER path:
                    # smoke MUST pass (import-smoke + full affected-test run; no
                    # repair-cap auto-integrate shortcut), and a green result does NOT
                    # touch main — it is recorded as a pending promotion candidate +
                    # rollback record for operator review, and the cycle branch is
                    # RETAINED (not cleaned up) as the apply/rollback artifact. This is
                    # what keeps runtime self-optimization reachable (Vector 1) while
                    # never letting the loop auto-mutate the live runtime (#603/#812).
                    if _smoke_passed:
                        record_gate_decision(
                            STATE_DIR, _cycle_id, True, 'runtime_slice_gate_passed', [],
                        )
                        # ── #822 (opus-review follow-up): harness-run causal
                        # micro-benchmark. Runs ONLY here — on the gate-PASS path,
                        # AFTER the #789 integrity re-hash above — never on
                        # blocked/violation/smoke-failed cycles (which would
                        # otherwise pay 2 worktrees + subprocesses and persist an
                        # AUTHORITATIVE entry for code that never lands), and
                        # never inside the pre/post integrity hash window (the
                        # entry this writes to state/heldout/microbench.json is
                        # itself a #789 fitness sidecar — writing it between
                        # _integrity_pre and _integrity_post fired a false
                        # 'sidecar_write_during_spawn' incident on EVERY measured
                        # cycle). Fail-open: a measurement failure must never
                        # affect the gate, which is already decided above.
                        _microbench_entry = None
                        try:
                            from nanobot.runtime.heldout.microbench import measure_cycle as _measure_cycle
                            _microbench_entry = _measure_cycle(
                                STATE_DIR, _selfevo_repo, _cycle_id, main_sha_before, cycle_branch, files_changed,
                            )
                            if _microbench_entry:
                                print(
                                    f"microbench: {_microbench_entry['module']} "
                                    f"{_microbench_entry['baseline_ms']:.2f}ms -> "
                                    f"{_microbench_entry['candidate_ms']:.2f}ms "
                                    f"({_microbench_entry['improvement_pct']:+.1f}%) (#822)"
                                )
                        except Exception:
                            _microbench_entry = None
                        _cand_id = _record_runtime_slice_candidate(
                            STATE_DIR, _selfevo_repo, _cycle_id, cycle_branch,
                            main_sha_before, files_changed, microbench=_microbench_entry,
                        )
                        print(
                            f'runtime-slice: gate green — promotion candidate {_cand_id} '
                            f'recorded for operator review; main left unchanged, '
                            f'{cycle_branch} retained (#812)'
                        )
                    else:
                        _rollback_reason = 'gate_failed'
                        print(
                            f'runtime-slice smoke: cap reached ({_repair_attempts}/'
                            f'{_max_repair_attempts}) without pass — {cycle_branch} kept '
                            f'for forensics (#812)'
                        )
                        record_gate_decision(STATE_DIR, _cycle_id, False, _rollback_reason, [])
                elif _smoke_passed:
                    if _main_drift:
                        # #846: origin/main already moved out-of-band during this
                        # cycle's spawn window — integrating onto the stale
                        # ``main_sha_before`` base would be wrong. The cycle's OWN
                        # work passed smoke, so we keep the gate decision True
                        # 'smoke_passed' — identical to the pre-#846 semantics of
                        # the ``push_rejected`` path this replaces (a mid-cycle push
                        # made the real push fail; main stayed unchanged, cycle not
                        # integrated). We skip the merge/push, leave the branch for
                        # forensics, and rely on the integrity incident recorded
                        # above to flag the out-of-band push. Metrics keyed on the
                        # gate bool see no new case.
                        record_gate_decision(STATE_DIR, _cycle_id, True, 'smoke_passed', [])
                        _rollback_reason = 'out_of_band_main_detected'
                        print(
                            f'integrate SKIPPED (out_of_band_main_detected); {cycle_branch} kept for '
                            'forensics, main left unchanged (#846)'
                        )
                    else:
                        # #877 RED-1/RED-2 (Opus adversarial review): classify the
                        # FULL surface from the real pre-switch origin/main through
                        # HEAD — not just the per-cycle delta the elif branches
                        # above already checked (that delta is base..HEAD, and on a
                        # switched cycle `base` IS the pre_spawn_sha, so it never
                        # sees whatever the switched-to base itself carries). A
                        # forged tree.json (instance-writable; tamper is DETECTED
                        # via the #789 sidecar hash but only LOGGED, never blocked)
                        # could otherwise point a switch at an EXISTENT forensic
                        # selfevo/cycle-* commit that itself carries a deny-set/
                        # mutation-surface violation OR a runtime-tier edit (#812:
                        # origin/main is script-tier-only by invariant — a retained
                        # runtime-tier commit was only ever a promotion CANDIDATE,
                        # never merged, and must never be smuggled onto origin/main
                        # via a switch) — cat-file -e only checks existence, never
                        # provenance or tier. A trivial script edit on top would
                        # then classify clean on the per-cycle delta alone. This
                        # check re-examines origin_main_observed..HEAD, which
                        # covers BOTH the base's own delta-from-real-main AND this
                        # cycle's edits in one pass, and hard-blocks on any
                        # deny-set / mutation-surface / runtime-tier base. It is a
                        # NO-OP on the non-switched path (base ==
                        # origin_main_observed, so this is exactly the same diff
                        # the elif branches above already cleared, always
                        # tier='script') and clean for any LEGITIMATE dormant
                        # line — a genuine ancestor + script edits reclassifies
                        # script-tier clean against real main.
                        #
                        # YELLOW fix: the shared classifier fails OPEN on a git
                        # error (returns clean/empty — see its docstring), which
                        # would read as "no violations -> integrate" here, a
                        # fail-open hole on a security-relevant check. On the
                        # SWITCHED path only (base != origin_main_observed; on the
                        # non-switched path this diff is exactly the
                        # already-cleared per-cycle delta, so an error here would
                        # be surprising and blocking it needlessly would just
                        # waste a cycle) we independently probe the same diff
                        # ourselves and fail CLOSED (block) if it errors, rather
                        # than trusting the shared helper's fail-open default.
                        _switched_base = main_sha_before != _origin_main_observed
                        _base_gate_error = False
                        if _switched_base:
                            import subprocess as _sp_basegate
                            try:
                                _base_diff_probe = _sp_basegate.run(
                                    _git_cmd(_selfevo_repo) + ['diff', '--name-only', _origin_main_observed, 'HEAD'],
                                    capture_output=True, text=True, timeout=30,
                                )
                                _base_gate_error = _base_diff_probe.returncode != 0
                            except Exception:
                                _base_gate_error = True

                        _base_files, _base_blocked, _base_mut, _base_tier = _changed_files_and_violations(
                            _selfevo_repo, _origin_main_observed,
                        )
                        _base_violations = _base_blocked + _base_mut
                        _base_runtime_tier = _base_tier == 'runtime'

                        if _base_gate_error:
                            _rollback_reason = 'switch_base_gate_error'
                            print(
                                f'switch-base gate: could not classify {_origin_main_observed[:12]}..HEAD '
                                f'— integration BLOCKED fail-closed, {cycle_branch} kept for forensics, '
                                'main left unchanged (#877)'
                            )
                            record_gate_decision(
                                STATE_DIR, _cycle_id, False, _rollback_reason,
                                ['base-surface classification error (fail-closed)'],
                            )
                            append_event(STATE_DIR, {
                                'phase': 'evolution_tree',
                                'reason': 'switch_base_gate_error',
                                'cycle_id': _cycle_id,
                                'base_sha': main_sha_before,
                                'origin_main_observed': _origin_main_observed,
                            })
                        elif _base_violations or _base_runtime_tier:
                            # deny-set / mutation-surface / runtime-tier base is caught.
                            _rollback_reason = 'switch_base_gate_blocked'
                            _reported_violations = list(_base_violations) or [
                                f'runtime-tier base (tier={_base_tier}) is not integrable to origin/main (#812)'
                            ]
                            print(
                                f'switch-base gate: {len(_reported_violations)} issue(s) found in '
                                f'{_origin_main_observed[:12]}..HEAD (tier={_base_tier}) — integration BLOCKED, '
                                f'{cycle_branch} kept for forensics, main left unchanged (#877)'
                            )
                            record_gate_decision(
                                STATE_DIR, _cycle_id, False, _rollback_reason, _reported_violations,
                            )
                            append_event(STATE_DIR, {
                                'phase': 'evolution_tree',
                                'reason': 'switch_base_gate_blocked',
                                'cycle_id': _cycle_id,
                                'base_sha': main_sha_before,
                                'origin_main_observed': _origin_main_observed,
                                'base_tier': _base_tier,
                                'violations': _base_violations,
                            })
                            # Never re-offer this poisoned/non-integrable sha as a
                            # switch target — otherwise select_switch_target
                            # keeps re-selecting it on every request (the
                            # #877 trigger is retired, #1225; the ranking stays).
                            try:
                                from nanobot.runtime import evolution_tree as _evo_tree_blk
                                _evo_tree_blk.mark_switch_blocked(
                                    STATE_DIR, main_sha_before, reason=_rollback_reason,
                                )
                            except Exception:
                                pass
                        else:
                            record_gate_decision(STATE_DIR, _cycle_id, True, 'smoke_passed', [])
                            # #877: expected_origin_main is the real pre-cycle
                            # origin/main (differs from main_sha_before only on a
                            # switched line) — see _integrate_cycle_to_main's
                            # docstring for why this is the correct lease value.
                            if do_integration:
                                _begin_bridge_checkpoint_phase(
                                    STATE_DIR, _bridge_cycle_owner_id, cycle_id=_cycle_id,
                                    branch=cycle_branch, base_sha=main_sha_before,
                                    head_sha=_bridge_cycle_phase_heads['smoke_gate'],
                                    phase='integration', repo_root=_selfevo_repo,
                                )
                                _integ = _integrate_cycle_to_main(
                                    _selfevo_repo, cycle_branch, main_sha_before,
                                    expected_origin_main=_origin_main_observed,
                                    cycle_id=_cycle_id,
                                    task_title=req.get('task_title') or None,
                                    demand_id=req.get('candidate_id') or None,
                                )
                            else:
                                _integ = {'ok': False, 'reason': 'explore_candidate_deferred'}
                                cand_score = float('-inf')
                                if meas_metric:
                                    _mcmd = meas_metric if " " in meas_metric else f"python {meas_metric}"
                                    import subprocess, re
                                    try:
                                        _p = subprocess.run(_mcmd, cwd=_selfevo_repo, shell=True, capture_output=True, text=True, timeout=120)
                                        if _p.returncode == 0:
                                            _nums = re.findall(r'[-+]?\d*\.\d+|\d+', _p.stdout)
                                            if _nums: cand_score = float(_nums[-1])
                                    except Exception: pass
                            if _integ['ok']:
                                if _bridge_checkpoint_enabled:
                                    _bridge_cycle_phase_heads['integration'] = _complete_bridge_checkpoint_phase(
                                        STATE_DIR, _bridge_cycle_owner_id,
                                        cycle_id=_cycle_id, branch=cycle_branch,
                                        base_sha=main_sha_before,
                                        head_sha=_bridge_cycle_phase_heads['smoke_gate'],
                                        phase='integration', repo_root=_selfevo_repo,
                                        integration_receipt={
                                            key: _integ[key]
                                            for key in ('ok', 'push_confirmed', 'main_sha_after')
                                        },
                                    )
                                _integrated = True
                                from nanobot.runtime.service_paths import is_delivered as _is_delivered
                                _delivered = _is_delivered(True, files_changed)
                                _service_only = not _delivered
                                try:
                                    from nanobot.runtime import archive as _archive_mod
                                    _archive_mod.record_stepping_stone(
                                        STATE_DIR, _cycle_id, files_changed,
                                        (backlog_title or req.get('task_title') or '').strip(),
                                    )
                                except Exception:
                                    pass  # steering archive is non-blocking (#844)
                                main_sha_after = _integ['main_sha_after']
                                # D1/D2 (ADR-035 Test Contract): a genuine
                                # integration success is the ONE thing that
                                # resolves a pending open increment for this
                                # lineage -- a `keep`-resumed attempt that
                                # finally succeeds must stop surfacing to the
                                # planner. record_cycle_outcome's own
                                # record_attempt_finished (below) never
                                # clears `pending` itself -- only this does.
                                # N3 (round 3 external re-check, architect
                                # resolution 2026-09-26): the branch is
                                # deleted only if the clear itself was saved
                                # (or there was nothing pending for this
                                # cycle) -- a failed save must not delete the
                                # branch a retry would still need.
                                try:
                                    from nanobot.runtime import open_increment as _open_increment_integrated

                                    _pending_cleared = _open_increment_integrated.clear_pending_on_integration(
                                        STATE_DIR, _cycle_id,
                                    )
                                except Exception:
                                    _pending_cleared = False
                                if _pending_cleared:
                                    _cleanup_cycle_branch(_selfevo_repo, cycle_branch)
                                else:
                                    print(
                                        f'integrate: pending-clear save failed for {cycle_branch}; '
                                        'branch kept (not cleaned up) for a retry'
                                    )
                                print(f'integrate: {cycle_branch} merged into main and pushed ({cycle_commit_count} commit(s))')
                                # #877: record this generation in the evolution tree
                                # (population = branches, generation = commit).
                                # reward is filled in later cycles from scorecard
                                # latest.json best-effort — kept simple for v1.
                                try:
                                    from nanobot.runtime import evolution_tree as _evo_tree
                                    _evo_tree.record_node(
                                        STATE_DIR, sha=main_sha_after, parent_sha=main_sha_before,
                                        branch=cycle_branch, cycle_id=_cycle_id, reward=None,
                                        repo_root=_selfevo_repo,
                                    )
                                except Exception:
                                    pass  # evolution tree bookkeeping is non-blocking (#877)
                            else:
                                _rollback_reason = _integ['reason']
                                main_sha_after = _integ.get('main_sha_after', main_sha_before)
                                print(
                                    f"integrate FAILED ({_rollback_reason}); {cycle_branch} kept for forensics, "
                                    'main left unchanged'
                                )
                else:
                    _rollback_reason = 'gate_failed'
                    print(
                        f'smoke: cap reached ({_repair_attempts}/{_max_repair_attempts}) without pass '
                        f'— leaving {cycle_branch} unintegrated (kept for forensics)'
                    )
                    record_gate_decision(STATE_DIR, _cycle_id, False, _rollback_reason, [])
            commits_pushed = cycle_commit_count if _integrated else 0

            # #939 Part C: persist skill-read fitness sidecar AFTER integration
            # outcome is known.  The bridge's spawn-boundary integrity check
            # (pre/post hash of FITNESS_SIDECARS) already completed above, so this
            # write is harness-side and lands OUTSIDE the protected window.  Only
            # call collect_skill_reads when the cycle actually integrated (success);
            # the birth-use guard inside skill_fitness.py sets confirmed=False when
            # the skill's last-edit commit differs from cycle_base_sha, so
            # authoring cycles always produce confirmed=False rows (recorded for
            # audit, never counted in fitness scoring).  A non-integrated cycle's
            # reads are discarded — the subagent did not ship, so no fitness credit.
            try:
                if _delivered:
                    _sf_count = mgr.collect_skill_reads()
                    if _sf_count:
                        print(f'skill-fitness: recorded {_sf_count} SKILL.md read(s) for cycle {_cycle_id}')
            except Exception:
                pass  # skill-fitness write errors are non-blocking

            # ADR-028 rule 5 (#1812): unlike skill-fitness credit above, this is
            # NOT gated on `_integrated` -- the obligation is to read today's
            # diary as the first action of the cycle, independent of whether
            # the cycle's own code change is later accepted. Gating it would
            # make a rejected cycle indistinguishable from one that skipped
            # the diary outright. `collect_day_file_reads` (subagent.py) hands
            # back the raw read list; the diary-specific interpretation and
            # persistence happens here, bridge-side, deliberately -- ADR-028
            # rule 4 keeps subagent.py's source free of this module's name.
            #
            # #1844: `diary_written` is decided the same way and for the same
            # reason -- from `files_changed` (this cycle's OWN commit diff,
            # already computed above regardless of the later gate verdict),
            # not gated on `_integrated`, so a rejected cycle's write attempt
            # stays distinguishable from one that never wrote at all.
            try:
                from nanobot.runtime import day_diary
                from nanobot.runtime.diary_fitness import record_cycle_diary_read
                _wrote_diary = day_diary.diary_relpath() in files_changed
                _diary_row = record_cycle_diary_read(
                    STATE_DIR, cycle_id=_cycle_id, reads=mgr.collect_day_file_reads(),
                    wrote=_wrote_diary,
                )
                if _diary_row:
                    print(
                        f"diary-fitness: cycle {_cycle_id} diary_read="
                        f"{_diary_row.get('diary_read')} position={_diary_row.get('tool_call_position')} "
                        f"diary_written={_diary_row.get('diary_written')}"
                    )
            except Exception as _diary_exc:
                print(f"diary-fitness: cycle {_cycle_id} collection failed: {_diary_exc}")
                _diary_row = {}
            if not _diary_row:
                _record_diary_fitness_marker(
                    STATE_DIR, _cycle_id, reads=[], wrote=_wrote_diary,
                )
            _write_post_cycle_censuses(STATE_DIR, _selfevo_repo)

            if _integrated and _should_regenerate_skills_index(_selfevo_repo, files_changed):
                try:
                    _skills_index_result = _regenerate_skills_index_if_needed(_selfevo_repo, files_changed)
                    if _skills_index_result['outcome'] != 'unchanged':
                        print(f"skills-index: {_skills_index_result['outcome']} ({_skills_index_result.get('reason', '')[:120]})")
                except Exception:
                    pass  # skills-index regeneration errors are non-blocking

            if _delivered and backlog_title and not _is_proposer_request(req):
                marked = _try_mark_backlog_done(
                    repo_root=_selfevo_repo,
                    backlog_title=backlog_title,
                    what_was_done=f'bridge subagent committed {commits_pushed} commit(s): {", ".join(files_changed[:3])}',
                    state_dir=STATE_DIR,
                    cycle_id=_cycle_id,
                )
                if marked:
                    # #678 F6: defense-in-depth — this commit already ran with zero
                    # gate; refuse to push if the diff somehow touches anything
                    # beyond memory/MEMORY.md bookkeeping.
                    if _diff_against_remote_touches_only(
                        _selfevo_repo, 'origin/main', {'memory/MEMORY.md'},
                    ):
                        _git2 = _git_cmd(_selfevo_repo)
                        if _push_main_or_report(_git2, 'bridge-memory', STATE_DIR):
                            print(f'bridge-memory: moved "{backlog_title[:60]}" to Completed in MEMORY.md')
                    else:
                        print(
                            'bridge-memory: backlog-done diff touched more than memory/MEMORY.md '
                            '— skipping ungated push (#678 F6)'
                        )

            # Memory archiver: run after each integrated commit if MEMORY.md is large or archive is stale
            if _integrated:
                try:
                    import importlib.util as _ilu
                    _arch_path = _selfevo_repo / 'scripts' / 'memory_archiver.py'
                    if _arch_path.exists():
                        _arch_spec = _ilu.spec_from_file_location('memory_archiver', _arch_path)
                        _arch_mod = _ilu.module_from_spec(_arch_spec)  # type: ignore[arg-type]
                        _arch_spec.loader.exec_module(_arch_mod)  # type: ignore[union-attr]
                        if _arch_mod.should_archive(_selfevo_repo):
                            _arch_result = _arch_mod.archive(
                                repo_root=_selfevo_repo,
                                state_root=STATE_DIR,
                                verbose=False,
                            )
                            if _arch_result.get('action') == 'archived':
                                _git3 = _git_cmd(_selfevo_repo)
                                _arch_declared_files = set(_arch_result.get('files_changed', []))
                                for _f in _arch_declared_files:
                                    _sp.run(_git3 + ['add', _f], capture_output=True)
                                _sp.run(_git3 + ['commit', '-m',
                                                 f'chore: archive {_arch_result.get("weeks_archived", 0)} week(s) to MEMORY_ARCHIVE.md'],
                                        capture_output=True)
                                # #678 F6: memory_archiver EXECUTES script code with
                                # zero gate; refuse to push if the commit's diff
                                # includes anything beyond the archiver's own
                                # declared output files.
                                if _diff_against_remote_touches_only(
                                    _selfevo_repo, 'origin/main', _arch_declared_files,
                                ):
                                    if _push_main_or_report(_git3, 'bridge-memory', STATE_DIR):
                                        print(f'bridge-memory: archived {_arch_result.get("weeks_archived", 0)} week(s) to MEMORY_ARCHIVE.md')
                                else:
                                    print(
                                        'bridge-memory: archiver diff touched files outside its declared '
                                        'output set — skipping ungated push (#678 F6)'
                                    )
                except Exception:
                    pass  # never block on archiver failure
        except SystemPromptOverflowError as exc:
            # #1300: the strict builder refused to assemble a prompt that cannot
            # hold every critical AGENTS.md section. Nothing was spawned, the
            # request keeps its pending state (no handled_ marker is written on
            # this path), and the cycle is recorded as a failure with its own
            # reason and exit code so the halt is visible where cycles are read.
            print(f'bridge: SYSTEM PROMPT OVERFLOW (#1300) — no subagent spawned: {exc}')
            _rollback_reason = 'system_prompt_overflow'
            _system_prompt_overflow_text = str(exc)[:500]
            _run_stop_reason = 'system_prompt_overflow'
            commits_pushed = 0
            append_event(STATE_DIR, {
                'phase': 'system_prompt', 'cycle_id': _cycle_id, 'overflow': True,
                'over_by': exc.over_by, 'cap': exc.cap, 'sections': exc.sections,
                # #1379: no ``chars`` here on purpose — the dashboard's prompt-fit
                # tile reads a row with ``chars`` as a built prompt, and this one
                # was refused. The breakdown reconciles to ``cap + over_by``.
                'dropped': list(exc.dropped),
                'trimmed': [],
                # #1313: 0 on the real strict-overflow path (every
                # declared-droppable section is already gone by the time the
                # cap gives up) — recorded explicitly, not omitted.
                'droppable_reserve_chars': exc.droppable_reserve_chars,
                # Preserve catalogue load/bound evidence if the final global
                # cap still refuses the prompt; None means no build evidence.
                'skills_catalogue': (
                    getattr(mgr, 'last_prompt_fit', {}).get('skills_catalogue')
                    if isinstance(getattr(mgr, 'last_prompt_fit', None), dict)
                    else None
                ),
                **_system_prompt_budget_fields(getattr(mgr, 'last_prompt_fit', None)),
            })
        except Exception as exc:
            print(f'bridge: unexpected error during cycle {cycle_branch}: {exc}')
            _rollback_reason = _rollback_reason or 'internal_error'
            commits_pushed = cycle_commit_count if _integrated else 0
            _latest_manager_gap = getattr(_last_call_gap_manager, "last_max_call_gap_s", None)
            if _latest_manager_gap is not None:
                _candidate_max_call_gap_s = max(
                    gap for gap in (_candidate_max_call_gap_s, _latest_manager_gap)
                    if gap is not None
                )
        finally:
            # Never leave the shared checkout stranded on a cycle branch.
            if not _integrated:
                _restored = _restore_to_main(_selfevo_repo, STATE_DIR, _cycle_id)
                if _restored is not True:
                    print(f'WARNING: failed to restore {_selfevo_repo} to main after cycle {cycle_branch}: {_restored}')
            try:
                _pre_spawn_sha_file.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            from nanobot.runtime.session_clock import compute_cycle_max_call_gap
            _manager_gaps = [
                _candidate_max_call_gap_s,
                getattr(_last_call_gap_manager, "last_max_call_gap_s", None),
            ]
            _candidate_max_call_gap_s = max(
                (gap for gap in _manager_gaps if gap is not None),
                default=None,
            )
            _candidate_max_call_gap_s = compute_cycle_max_call_gap(
                STATE_DIR,
                _cycle_id,
                fallback_gap=_candidate_max_call_gap_s,
            )
        except Exception:
            pass
        return {
            'status': 1,
            'max_call_gap_s': _candidate_max_call_gap_s,
            'cycle_branch': locals().get('cycle_branch', ''),
            'main_sha_before': locals().get('main_sha_before', ''),
            'main_sha_after': locals().get('main_sha_after', locals().get('main_sha_before', '')),
            'files_changed': locals().get('files_changed', []),
            'cycle_commit_count': locals().get('cycle_commit_count', 0),
            'smoke_passed': locals().get('_smoke_passed', False),
            'smoke_output': locals().get('_smoke_output', ''),
            'smoke_ran': locals().get('_smoke_ran', False),
            'repair_attempts': locals().get('_repair_attempts', 0),
            'max_repair_attempts': locals().get('_max_repair_attempts', 0),
            'auto_committed': locals().get('_auto_committed', False),
            'integrity_changed': locals().get('_integrity_changed', []),
            'rollback_reason': locals().get('_rollback_reason', ''),
            'integrated': locals().get('_integrated', False),
            'delivered': locals().get('_delivered', False),
            'score': locals().get('cand_score', float('-inf')),
            'cycle_tier': locals().get('_cycle_tier', 'script'),
            'subagent_task_id': locals().get('_subagent_task_id', None),
            # #1546: falls back to the primary task_id itself when the repair
            # loop never ran (or never produced an "ok" attempt) — see
            # _authoritative_subagent_task_id above.
            'citation_subagent_task_id': locals().get(
                '_citation_subagent_task_id', locals().get('_subagent_task_id', None),
            ),
            'executor_llm_error': locals().get('_executor_llm_error_text', ''),
            'system_prompt_overflow': locals().get('_system_prompt_overflow_text', ''),
            'run_stop_reason': locals().get('_run_stop_reason', ''),
            'handled_disposition': _handled_disposition,
            'prompt_fit_rung': locals().get('_prompt_fit_rung'),
            'origin_main_observed': locals().get('_origin_main_observed', locals().get('main_sha_before', '')),
            'bridge_checkpoint_enabled': locals().get('_bridge_checkpoint_enabled', False),
            'bridge_cycle_owner_id': _bridge_cycle_owner_id,
            'bridge_cycle_phase_heads': dict(_bridge_cycle_phase_heads),
        }


    # ADR-035 rule 1 (#1942): the planning session already ran, before
    # selection, above -- `_planning_result` (and the plan this whole cycle
    # was built from) is already in scope. This used to be a second call
    # site, positioned here per ADR-031 rule 5's original ("after selection,
    # before the executor spawns") ordering; rule 1 supersedes that ordering
    # entirely, so this is no longer a second planning session.

    _explore_n, _explore_metric = _parse_explore_mode(req)
    if _explore_n > 1:
        if not _explore_metric:
            _explore_n = 1
        else:
            try:
                from datetime import datetime as _dt_explore
                from nanobot.runtime import day_key
                from nanobot.runtime.cycle_ledger import read_events, record_explore_started
                _today = day_key.day_key()

                def _is_today_explore(event: dict) -> bool:
                    if event.get('phase') != 'explore_started' or not event.get('ts'):
                        return False
                    try:
                        parsed_ts = _dt_explore.fromisoformat(str(event['ts']).replace('Z', '+00:00'))
                        return day_key.day_key(parsed_ts) == _today
                    except Exception:
                        return False

                _daily_explores = sum(1 for e in read_events(STATE_DIR) if _is_today_explore(e))
                if _daily_explores >= 1:
                    _explore_n = 1
                else:
                    record_explore_started(STATE_DIR, _cycle_id, _explore_n, _explore_metric)
            except Exception:
                pass

    if _explore_n <= 1:
        _res = await _evaluate_candidate(_cycle_id, True)
        # ADR-031 rule 7 (#1852): the overhead ratio, from day one. Explore
        # mode (multiple candidates evaluated for one cycle) is deliberately
        # left out here -- one planning session's ticks would otherwise be
        # divided across several executor runs with no principled split, and
        # explore mode is not this record's subject. The single-candidate
        # path is the overwhelming majority of cycles.
        try:
            from nanobot.runtime.planning_fitness import record_cycle_overhead
            _exec_task_id = _res.get('subagent_task_id')
            _exec_iterations = None
            if _exec_task_id:
                _exec_telem_path = STATE_DIR / 'subagents' / f'{_exec_task_id}.json'
                if _exec_telem_path.is_file():
                    _exec_telem = json.loads(_exec_telem_path.read_text(encoding='utf-8'))
                    _exec_iterations = len((_exec_telem.get('context_usage') or {}).get('iterations') or [])
            record_cycle_overhead(
                STATE_DIR, cycle_id=_cycle_id, planning_ran=_planning_result['ran'],
                planning_iterations=_planning_result['iterations_used'],
                execution_iterations=_exec_iterations,
            )
        except Exception:
            pass  # planning-overhead write errors are non-blocking
    else:
        candidates_results = []
        _explore_candidate_gaps: list[float | None] = []
        for cand_idx in range(_explore_n):
            _cand_id = f"{_cycle_id}-{cand_idx+1}"
            _cres = await _evaluate_candidate(_cand_id, False, _explore_metric)
            _explore_candidate_gaps.append(_cres.get('max_call_gap_s'))
            if _cres.get('status') == 0:
                continue
            
            if _cres.get('smoke_passed'):
                try:
                    from nanobot.runtime.cycle_ledger import record_explore_candidate
                    record_explore_candidate(STATE_DIR, _cycle_id, _cand_id, _cres['score'])
                except Exception: pass
            candidates_results.append(_cres)
            
        if not candidates_results:
            _res = {'status': 0}
        else:
            _smoke_passers = [c for c in candidates_results if c.get('smoke_passed')]
            if not _smoke_passers:
                _res = candidates_results[-1]
            else:
                _smoke_passers.sort(key=lambda c: c['score'], reverse=True)
                _winner = _smoke_passers[0]
                try:
                    from nanobot.runtime.cycle_ledger import record_explore_selected
                    record_explore_selected(STATE_DIR, _cycle_id, _winner['cycle_branch'])
                except Exception: pass
                
                try:
                    _integ = _integrate_cycle_to_main(
                        STATE_DIR.parent / 'eeebot-self-evolving',
                        _winner['cycle_branch'],
                        _winner['main_sha_before'],
                        expected_origin_main=_winner['origin_main_observed'],
                        cycle_id=_cycle_id,
                        task_title=req.get('task_title') or None,
                        demand_id=req.get('candidate_id') or None,
                    )
                    if _integ['ok']:
                        _winner['integrated'] = True
                        _mark_integrated_delivery(_winner)
                        _winner['rollback_reason'] = ''
                        _winner['main_sha_after'] = _integ.get('main_sha_after', _winner['main_sha_before'])
                        # N3 (round 3 external re-check, architect
                        # resolution 2026-09-26): the explore-winner path
                        # is ALSO a genuine integration success -- must
                        # clear a pending open increment for this
                        # cycle_id, same as the normal gate path and the
                        # late-push path. No separate branch-cleanup call
                        # exists at this specific site to gate.
                        try:
                            from nanobot.runtime import open_increment as _open_increment_explore

                            _open_increment_explore.clear_pending_on_integration(STATE_DIR, _cycle_id)
                        except Exception:
                            pass
                        try:
                            from nanobot.runtime import archive as _archive_mod
                            _archive_mod.record_stepping_stone(
                                STATE_DIR, _cycle_id, _winner['files_changed'],
                                (backlog_title or req.get('task_title') or '').strip()
                            )
                        except Exception: pass
                    else:
                        _winner['integrated'] = False
                        _winner['rollback_reason'] = _integ['reason']
                except Exception: pass
                
                _res = _winner

        # Bridge planning and telemetry use the base cycle ID; candidate
        # execution also returns a suffixed-ID local gap. Aggregate both after
        # every explore candidate has completed.
        try:
            from nanobot.runtime.session_clock import compute_explore_cycle_max_call_gap
            _res['max_call_gap_s'] = compute_explore_cycle_max_call_gap(
                STATE_DIR, _cycle_id, _explore_candidate_gaps,
            )
        except Exception:
            _res['max_call_gap_s'] = max(
                (gap for gap in _explore_candidate_gaps if gap is not None),
                default=None,
            )

    if _res.get('status') == 0:
        return 0

    _bridge_checkpoint_enabled = bool(_res.get('bridge_checkpoint_enabled'))
    _bridge_cycle_owner_id = _res.get('bridge_cycle_owner_id')
    _bridge_cycle_phase_heads = dict(_res.get('bridge_cycle_phase_heads') or {})
    _selfevo_repo = STATE_DIR.parent / 'eeebot-self-evolving'
    cycle_branch = _res['cycle_branch']
    main_sha_before = _res['main_sha_before']
    main_sha_after = _res['main_sha_after']
    files_changed = _res['files_changed']
    cycle_commit_count = _res['cycle_commit_count']
    _smoke_passed = _res['smoke_passed']
    _smoke_output = _res['smoke_output']
    _smoke_ran = _res['smoke_ran']
    _repair_attempts = _res['repair_attempts']
    _max_repair_attempts = _res['max_repair_attempts']
    _auto_committed = _res['auto_committed']
    _integrity_changed = _res['integrity_changed']
    _rollback_reason = _res['rollback_reason']
    _integrated = _res['integrated']
    _delivered = _res.get('delivered', _integrated)
    _cycle_tier = _res.get('cycle_tier', 'script')
    _subagent_task_id = _res.get('subagent_task_id')
    _citation_subagent_task_id = _res.get('citation_subagent_task_id', _subagent_task_id)
    _executor_llm_error_text = str(_res.get('executor_llm_error') or '')
    _system_prompt_overflow_text = str(_res.get('system_prompt_overflow') or '')
    _prompt_fit_rung = None
    commits_pushed = cycle_commit_count if _integrated else 0
    import subprocess as _sp

    # Write a real completed result to state/subagents/results/ so the coordinator
    # can see that the subagent actually ran (not just a blocked stub).
    # This prevents the coordinator from marking subagents_unused=true every cycle.
    # R12: summarise the smoke-gate repair loop; a capped failure ends "blocked".
    _revision_record = revision_outcome(
        revisions=_repair_attempts,
        smoke_passed=_smoke_passed,
        cap=_max_repair_attempts,
        last_smoke_output=_smoke_output,
    ) if _smoke_ran else None
    _bridge_status = 'completed'
    if _revision_record and _revision_record['outcome'] == 'blocked':
        _bridge_status = 'blocked'
    if _rollback_reason in ('executor_llm_error', 'system_prompt_overflow', LLM_SUPPLIER_PAUSED_REASON):
        # #1280 / #1300: the executor's LLM call never returned, or no
        # executor was spawned because the prompt could not hold its critical
        # sections, and nothing was committed — this is `blocked`, not a new
        # spelling. `blocked` is one
        # of the two statuses `_recent_failure_match` already treats as a
        # failure (with rollback.reason set it matches on either test), so
        # the 24 h suppression window and the proposer's "recent failures"
        # context see the outage cycle; a fresh status would have been
        # invisible to every reader, which is how twelve such cycles read
        # `completed` on 2026-09-04.
        # #1765: `llm_supplier_paused` joins this list for the artifact's own
        # `result_status` only — the reason string itself (not `blocked`) is
        # what `_recent_failure_match`/`_SKIP_ROLLBACK_REASONS` key on, and
        # that path explicitly EXEMPTS this reason from ever seeding
        # suppression (see `_SKIP_ROLLBACK_REASONS` below).
        _bridge_status = 'blocked'
    _rollback = {
        'integrated': _integrated,
        'cycle_branch': cycle_branch,
        'main_sha_before': main_sha_before,
        'main_sha_after': main_sha_after,
        'reason': _rollback_reason,
        # #666: bridge committed uncommitted subagent work itself (see
        # _auto_commit_uncommitted_work) because the subagent finished without
        # a git commit despite having a dirty working tree.
        'auto_committed': _auto_committed,
    }
    _result_artifact = {
        'result_status': _bridge_status,
        'status': _bridge_status,
        'materialized_from': 'bridge_llm_execution',
        'terminal_reason': None,
        'blocker': {},
    }
    _write_bridge_completed_result(
        state_dir=STATE_DIR,
        req=req,
        request_id=request_id,
        cycle_id=req.get('cycle_id') or '',
        goal_id=goal_id,
        files_changed=files_changed,
        commits_pushed=commits_pushed,
        result_status=_bridge_status,
        revisions=_revision_record,
        backlog_title=backlog_title,
        delivered=_delivered,
        rollback=_rollback,
        # #789: a spawn-window fitness-sidecar write is surfaced in the
        # cycle's own learnings so the gate/history reflects the incident.
        extra_learnings=(
            (
                [
                    'INTEGRITY WARNING (#789): fitness sidecar(s) '
                    f'{", ".join(_integrity_changed)} were written during the '
                    'subagent spawn window — only the harness may write fitness '
                    'inputs; recorded as an integrity ledger incident.'
                ]
                if _integrity_changed else []
            )
            + (
                # #1280: the provider error the executor died on, so the
                # proposer's "recent failures" context and a reader of the
                # result see WHY nothing was produced, not just that it wasn't.
                [f'EXECUTOR LLM ERROR (#1280): {_executor_llm_error_text}']
                if _executor_llm_error_text else []
            )
            + (
                # #1300: why no executor ran — the sections and the overshoot.
                [f'SYSTEM PROMPT OVERFLOW (#1300): {_system_prompt_overflow_text}']
                if _system_prompt_overflow_text else []
            )
            or None
        ),
    )
    # #720: terminal ledger row, written in the SAME step as the result/merge
    # above (never deferred) so the ledger and git state can't diverge.
    # Outcome mapping: integrated -> success; an unexpected exception ->
    # failed even with zero commits (not a clean no-op); zero commits
    # otherwise -> partial (verify-materialized no-op, nothing to gate);
    # anything else with commits but not integrated (gate/mutation-surface
    # rejection, integrate failure) -> failed. Timeouts (subagent-spawn,
    # repair-turn asyncio.wait_for) fold into the normal commit/gate
    # accounting above rather than a distinct outcome.
    from nanobot.runtime.service_paths import is_service_only as _is_service_only_branch
    _service_only = bool(_integrated and _is_service_only_branch(files_changed))
    _delivered = bool(_integrated and not _service_only)
    if _service_only:
        _cycle_outcome = 'partial'
        _rollback_reason = 'service_only'
    elif _integrated:
        _cycle_outcome = 'success'
    elif _rollback_reason == 'push_pending':
        # #1709: the cycle gate-passed and merged locally; only the final
        # push exhausted its transient-error retries. Nothing about the WORK
        # failed — distinct from 'failed' so exit_streak/futility/cooling
        # (see their own call sites) don't count it as one.
        _cycle_outcome = 'push_pending'
    elif _rollback_reason == LLM_SUPPLIER_PAUSED_REASON:
        # #1765: the supplier (gateway/model provider) could not serve us —
        # distinct from 'failed' so repeat_failure_rate, wasted_attempts,
        # demand cooling and futility (see their own call sites) never count
        # an outage as a defect of the work or the proposal.
        _cycle_outcome = 'paused-supplier'
    elif _rollback_reason in ('internal_error', 'executor_llm_error', 'system_prompt_overflow'):
        # #1280: an executor whose LLM call never returned is a failure with
        # zero commits, not a `partial` no-op — `partial` is what eleven
        # outage cycles read on 2026-09-04 and it kept every reader calm.
        # #1300: likewise a cycle that never spawned because its prompt could
        # not hold every critical section.
        _cycle_outcome = 'failed'
    elif _cycle_tier == 'runtime' and _smoke_passed and cycle_commit_count > 0:
        # #812: a green runtime-slice cycle produced a valid promotion candidate.
        # It never touches main (never 'success'), but it is NOT a failure — mark
        # it distinctly so fitness/analytics don't read it as a failed cycle.
        _cycle_outcome = 'promotion_candidate'
    elif cycle_commit_count == 0:
        _cycle_outcome = 'partial'
    else:
        _cycle_outcome = 'failed'
    # #1118: 'partial'/'failed' rows are the only ambiguous case (see
    # _derive_cycle_verdict's docstring) — attempt to resolve them further by
    # reading the executor's OWN structured final answer for this cycle's
    # subagent (best-effort, fail-open, no new LLM call). A confirmed
    # ``outcome: skipped`` self-report upgrades the verdict reason so a
    # verified already-done skip records 'reject', not 'inconclusive'.
    _verdict_reason_hint = _rollback_reason
    if _cycle_outcome in ('partial', 'failed') and not _rollback_reason:
        if _executor_reported_skipped(STATE_DIR, _subagent_task_id):
            _verdict_reason_hint = 'executor_reported_skipped'
    if _service_only:
        _verdict_reason_hint = 'service_only'
    _verdict, _verdict_reason = _derive_cycle_verdict(_cycle_outcome, _verdict_reason_hint)
    try:
        from nanobot import crash_record as _run_record
        if not _res.get('run_stop_reason'):
            _run_record.set_run_metadata(
                # A service-only cycle merged cleanly and the bridge run
                # completed; only its delivery verdict is non-success.
                classification=(
                    "completion" if _cycle_outcome == "success" or _service_only else "failed"
                ),
                reason=_rollback_reason or _cycle_outcome,
            )
    except Exception:
        pass
    _lesson_candidate: dict[str, object] | None = None
    if _delivered:
        _lesson_candidate = {"condition_met": bool(
            _has_meaningful_lesson(_artifact_data)
            and _has_delta_evidence(_artifact_data, repo_root=_selfevo_repo, backlog_title=backlog_title)
        ), "queued": False}
    # #1578: resolve and record the bridge-side lesson candidate outcome before
    # the terminal ledger row is appended. This makes the row self-contained:
    # an observer can distinguish no qualifying condition, a queued candidate,
    # and a refusal without joining a later sink.
    if _delivered and _lesson_candidate and _lesson_candidate["condition_met"]:
        try:
            from nanobot.runtime.knowledge_curator import queue_bridge_lesson_candidate

            _lesson_condition, _lesson_detail, _lesson_evidence = _lesson_candidate_parts(
                _artifact_data, backlog_title=backlog_title, cycle_id=_cycle_id,
            )
            if _lesson_condition and _lesson_detail:
                try:
                    _refusal: dict[str, str] = {}
                    _queued = queue_bridge_lesson_candidate(
                        STATE_DIR,
                        cycle_id=req.get('cycle_id') or '',
                        condition=_lesson_condition,
                        detail=_lesson_detail,
                        evidence=_lesson_evidence,
                        refusal=_refusal,
                    )
                    _lesson_candidate["queued"] = bool(_queued)
                    if not _queued:
                        _lesson_candidate["refusal_reason"] = _refusal.get("reason", "candidate_rejected")
                    _lesson_candidate["queued"] = False
                except Exception as _exc:
                    _lesson_candidate["refusal_reason"] = f"journal_write_failed:{type(_exc).__name__}"
            else:
                _lesson_candidate["refusal_reason"] = "condition_or_detail_unavailable"
                _lesson_candidate["queued"] = False
        except Exception as _exc:
            _lesson_candidate["refusal_reason"] = f"candidate_setup_failed:{type(_exc).__name__}"

    change_subject = ""
    change_shape = None
    if _integrated and _selfevo_repo.is_dir():
        try:
            # ADR-035 keep-work architect addendum (#1942 B2): two bugs fixed
            # together here.
            #
            # (1) `cycle_branch` is ALREADY DELETED by `_cleanup_cycle_branch`
            # (called right after a successful integration, well before this
            # point) -- querying it by name always failed and silently fell
            # to the `except` branch below, REGARDLESS of checkpoints. The
            # commits are not gone (the `--no-ff` merge keeps full history,
            # never a squash), only the branch NAME is; querying
            # `main_sha_before..HEAD` (HEAD sits on `main`, post-merge, at
            # this point) reads the same commits by their now-current
            # reachability instead.
            #
            # (2) The branch's raw HEAD may itself be a checkpoint commit
            # (the executor's own last action, with no separate wrap-up
            # commit) -- classify the latest NON-artificial, non-merge
            # commit's subject instead, or telemetry would read "selfevo:
            # checkpoint -- ..." as the cycle's shape. `^merge:` is excluded
            # too (bridge's own mechanical integration subject), matching
            # `_recent_activity_context`'s existing `merge:` filter.
            #
            # A cycle whose ONLY commits are checkpoints (killed and resumed
            # entirely inside checkpoints, no real closing commit) has
            # nothing left to classify here -- `change_shape` is explicitly
            # "unknown" rather than "unclassified", which `record_cycle_outcome`
            # drops from the row entirely (not in its known-values set) rather
            # than persisting a wrong-but-plausible-looking classification.
            from nanobot.runtime.commit_markers import ARTIFICIAL_COMMIT_GREP_PATTERNS
            subject_result = _sp.run(
                _git_cmd(_selfevo_repo) + [
                    "log", "-1", "--format=%s", "--invert-grep", "-i",
                    "--grep=^merge:",
                    # #1857: the post-integration skills/index.md regeneration
                    # commit -- bridge-mechanical bookkeeping, same category
                    # as the merge commit, not this cycle's own work.
                    "--grep=^chore: regenerate skills/index.md",
                    *(f"--grep={p}" for p in ARTIFICIAL_COMMIT_GREP_PATTERNS),
                    f"{main_sha_before}..HEAD",
                ],
                capture_output=True, text=True, check=True,
            )
            change_subject = subject_result.stdout.strip()
            change_shape = classify_subject(change_subject) if change_subject else "unknown"
        except Exception:
            change_shape = "unknown"
    # #1850: capture iterations consumed by the executor subagent against the
    # cycle's active limit.
    _iterations_used: int | None = None
    if _subagent_task_id:
        try:
            _telem_file = STATE_DIR / 'subagents' / f'{_subagent_task_id}.json'
            if _telem_file.is_file():
                _telem = json.loads(_telem_file.read_text(encoding='utf-8'))
                _iters_list = (_telem.get('context_usage') or {}).get('iterations')
                if isinstance(_iters_list, list):
                    _iterations_used = len(_iters_list)
        except Exception:
            _iterations_used = None
    _max_call_gap_s = _res.get("max_call_gap_s")
    record_cycle_outcome(
        STATE_DIR, _cycle_id, _cycle_outcome, _rollback_reason, files_changed, cycle_branch,
        lesson_candidate=_lesson_candidate,
        verdict=_verdict, verdict_reason=_verdict_reason,
        # #1281: also on success — a cycle the auto-commit net carried past a
        # dead executor is countable from this row alone.
        executor_llm_error=bool(_executor_llm_error_text),
        lane=req.get('lane') or None,
        prompt_fit_rung=_res.get('prompt_fit_rung'),
        change_shape=change_shape,
        retry_key=req.get('retry_key') or None,
        iterations_used=_iterations_used,
        iterations_limit=resolved_iterations,
        # ADR-035 rule 1: "the plan carries its own size ... the harness
        # records the actual count [iterations_used, above] beside it."
        # `_planning_result` is this same cycle's planning-session output,
        # set unconditionally earlier in this function before the explore-
        # mode branch.
        iterations_predicted=_planning_result.get('iterations_planned'),
        max_call_gap_s=_max_call_gap_s,
        # #1709 increment 2: only a push_pending row needs the base it
        # merged against — _finish_pending_pushes reads this back to tell
        # "origin/main unchanged" (safe to redo) from "moved" (superseded).
        main_sha_before=(main_sha_before if _cycle_outcome == 'push_pending' else None),
        checkpoint_owner_id=(
            _bridge_cycle_owner_id if _cycle_outcome == 'push_pending' and _bridge_checkpoint_enabled else None
        ),
        checkpoint_mode=(
            'checkpointed' if _bridge_checkpoint_enabled and _cycle_outcome == 'push_pending' else
            'legacy' if _cycle_outcome == 'push_pending' else None
        ),
        real_result=_real_result_ledger_inputs(_result_artifact),
        delivered=_delivered,
        delivery_state="known" if files_changed else "unknown",
        # #1959 F5: ledger real_result derives from the same artifact payload.
        # #1765: the classifier's decision AND the raw error text, together,
        # so a misclassification is auditable after the fact — never just
        # the derived outcome/reason with the evidence discarded.
        llm_error_classification=(
            {
                "class": _classify_llm_error(_executor_llm_error_text),
                "raw_error": _executor_llm_error_text[:400],
            }
            if _executor_llm_error_text else None
        ),
        handled_disposition=_res.get('handled_disposition'),
    )
    # #721: post-cycle tag at the terminal HEAD, same outcome value as the
    # ledger row above. Integrated -> main_sha_after (shared checkout stayed on
    # main, now at the merge commit). Not integrated -> the cycle branch's own
    # tip if it still exists (the finally block above only restores the shared
    # checkout to main; it does not delete the cycle branch ref except on a
    # successful integrate), falling back to main_sha_before when there were no
    # commits at all (or the branch ref lookup itself fails).
    _post_tag_sha = (
        main_sha_after if _integrated
        else (_safe_rev_parse(_selfevo_repo, cycle_branch) or main_sha_before)
    )
    _tag_cycle_post(_selfevo_repo, _cycle_id, _cycle_outcome, _post_tag_sha)

    # Reporting-only citation signal from bounded proposal/transcript fields.
    try:
        from nanobot.runtime.lesson_v2 import (
            read_executor_result as _read_executor_result,
            record_citations as _record_lesson_citations,
        )
        # #1546: the authoritative-attempt resolution (primary vs. a later
        # repair spawn that actually completed), not the fixed primary
        # `_subagent_task_id` used by the diagnostics above.
        _executor_result = _read_executor_result(STATE_DIR, _citation_subagent_task_id)
        # Fallback only: normally the request carries the exact context sent
        # to the executor; reconstruction is explicitly labelled otherwise.
        _selector_provenance = _lesson_selection_provenance(
            STATE_DIR.parent / 'eeebot-self-evolving',
            str(req.get('task_title') or req.get('semantic_task_id') or ''),
            str(req.get('target_path') or ''),
        ) if 'lessons_context' not in req else None
        _record_lesson_citations(
            STATE_DIR,
            _cycle_id,
            executor_result=_executor_result,
            lessons_context=req.get('lessons_context'),
            selector_provenance=_selector_provenance,
        )
    except Exception:
        pass

    if _rollback_reason and _rollback_reason != LLM_SUPPLIER_PAUSED_REASON:
        # #1765: a supplier outage produces no error card — it is not a
        # pitfall of the task, and #1728's infra-class exclusion exists
        # precisely to keep gateway weather out of executor-facing lessons;
        # not writing the card at all is simpler and stronger than writing
        # one and excluding it downstream.
        # #1041 Part 2: record structured error on gate rejection/rollback into lessons/errors.yaml
        # #1662: track structured error recording outcomes in cycle ledger
        # The card is written, committed and pushed from an ISOLATED checkout
        # of origin/main under the state dir — never from the live checkout,
        # whose HEAD is the cycle branch carrying whatever the executor
        # committed. The #678 F6 guard then measures the card commit alone,
        # so a rollback in a cycle that already committed code still ships
        # its card while the cycle's code stays behind. The live working tree
        # is not touched by this path (asserted by
        # tests/test_error_card_recording_ledger.py).
        _rec_status = "not_created"
        _rec_skip_reason: str | None = None
        _rec_card_commit: str | None = None
        _rec_card_id: str | None = None
        _rec_write_error: str | None = None
        try:
            import shutil as _rec_shutil
            _rec_wt = Path(STATE_DIR) / "error_card_wt"
            _git_main = _git_cmd(_selfevo_repo)
            # A crashed earlier run may have left the directory (and its
            # worktree registration) behind; clear both or every later
            # attempt reports worktree_add_failed.
            if _rec_wt.exists():
                _sp.run(_git_main + ['worktree', 'remove', '--force', str(_rec_wt)], capture_output=True)
                _rec_shutil.rmtree(_rec_wt, ignore_errors=True)
            _sp.run(_git_main + ['worktree', 'prune'], capture_output=True)
            _wt_add = _sp.run(
                _git_main + ['worktree', 'add', '--detach', str(_rec_wt), 'origin/main'],
                capture_output=True,
            )
            if _wt_add.returncode != 0:
                _rec_skip_reason = "worktree_add_failed"
            else:
                try:
                    _write_result = _write_structured_error(
                        repo_root=_rec_wt,
                        cycle_id=req.get('cycle_id') or '',
                        reason=_rollback_reason,
                        violated_check=_rollback_reason,
                        budget_used={},
                        backlog_title=backlog_title,
                        retry_key=req.get('retry_key'),
                    )
                    _rec_write_status = _write_result.get("status")
                    if _rec_write_status == "already_recorded":
                        # #1710: the card for this cycle_id/date already exists
                        # on origin/main (a prior attempt's card, already
                        # committed and pushed) -- an executor retry finding it
                        # again is not a write failure, there is nothing to
                        # commit or push this attempt.
                        _rec_status = "already_recorded"
                        _rec_card_id = _write_result.get("error_id")
                    elif _rec_write_status == "write_failed":
                        _rec_skip_reason = "write_failed"
                        _rec_write_error = _write_result.get("error")
                    else:
                        _git_wt = _git_cmd(_rec_wt)
                        _sp.run(_git_wt + ['add', 'lessons/errors.yaml'], capture_output=True)
                        if (_rec_wt / 'lessons' / 'archive').exists():
                            _sp.run(_git_wt + ['add', 'lessons/archive/'], capture_output=True)
                        _sp.run(
                            _git_wt + ['commit', '-m', f'chore: record structured error for [{req.get("cycle_id","")[:12]}]'],
                            capture_output=True,
                        )
                        _rec_head = _sp.run(_git_wt + ['rev-parse', 'HEAD'], capture_output=True, text=True)
                        if _rec_head.returncode == 0 and _rec_head.stdout.strip():
                            _rec_card_commit = _rec_head.stdout.strip()
                        _error_allowed: set[str] = {'lessons/errors.yaml'}
                        try:
                            import subprocess as _sp_diff1041
                            _diff_out = _sp_diff1041.run(
                                _git_wt + ['diff', '--name-only', 'origin/main...HEAD'],
                                capture_output=True, text=True,
                            )
                            for _f in _diff_out.stdout.splitlines():
                                _f = _f.strip()
                                if _f.startswith('lessons/archive/'):
                                    _error_allowed.add(_f)
                        except Exception:
                            pass
                        # Same #678 F6 guard as before, now measured against the
                        # isolated ref: origin/main...HEAD there is the card
                        # commit and nothing else.
                        if _diff_against_remote_touches_only(
                            _rec_wt, 'origin/main', _error_allowed,
                        ):
                            if _push_main_or_report(_git_wt, 'bridge-error', STATE_DIR, refspec='HEAD:main'):
                                _rec_status = "created"
                                # Refresh the live checkout's remote-tracking ref only;
                                # its working tree and local main are left alone.
                                _sp.run(_git_main + ['fetch', 'origin', 'main'], capture_output=True)
                                print('bridge-error: recorded structured error to lessons/errors.yaml')
                            else:
                                _rec_skip_reason = "push_rejected"
                        else:
                            _rec_skip_reason = "diff_touched_more_than_errors_yaml"
                            print(
                                'bridge-error: error diff touched more than lessons/errors.yaml '
                                '— skipping ungated push (#678 F6)'
                            )
                finally:
                    _sp.run(_git_main + ['worktree', 'remove', '--force', str(_rec_wt)], capture_output=True)
                    _rec_shutil.rmtree(_rec_wt, ignore_errors=True)
                    _sp.run(_git_main + ['worktree', 'prune'], capture_output=True)
        except Exception as _rec_exc:
            _rec_skip_reason = f"exception:{type(_rec_exc).__name__}"
            pass  # fail-open

        # #1710: name the attempt (e.g. "2/3") when this rollback is an
        # executor-LLM-error retry of the same retry_key (ADR-035 rule 1,
        # #1942: cycle_id is a fresh uuid every cycle, retry_key is the
        # cross-cycle-stable id -- see _retry_key_for) -- the same counter
        # `_decide_handled_marker` above just wrote/read. Absent for every
        # other rollback reason, which has no retry structure to name.
        _rec_attempt: str | None = None
        try:
            _retry_path = _llm_error_retry_path(req.get('retry_key'))
            if _retry_path is not None and _retry_path.exists():
                _retry_data = json.loads(_retry_path.read_text(encoding='utf-8'))
                _retry_count = int(_retry_data.get('count') or 0)
                if _retry_count:
                    _retry_max = int(_retry_data.get('max') or LLM_ERROR_MAX_RETRIES)
                    _rec_attempt = f"{_retry_count}/{_retry_max}"
        except Exception:
            pass

        try:
            _rec_evt = {
                "phase": "error_card_recording",
                "cycle_id": req.get("cycle_id") or "",
                "status": _rec_status,
                "rollback_reason": _rollback_reason,
            }
            if _rec_card_commit:
                _rec_evt["card_commit"] = _rec_card_commit
            if _rec_card_id:
                _rec_evt["card_id"] = _rec_card_id
            if _rec_skip_reason:
                _rec_evt["skip_reason"] = _rec_skip_reason
            if _rec_write_error:
                _rec_evt["error"] = _rec_write_error
            if _rec_attempt:
                _rec_evt["attempt"] = _rec_attempt
            append_event(STATE_DIR, _rec_evt)
        except Exception:
            pass

    if _bridge_checkpoint_enabled:
        try:
            from nanobot.runtime import phase_checkpoint as _phase_checkpoint
            _final_checkpoint = _phase_checkpoint.load_checkpoint(
                STATE_DIR, owner_id=_bridge_cycle_owner_id,
            )
            if (
                _final_checkpoint is not None
                and _final_checkpoint.status == 'complete'
                and _final_checkpoint.cycle_id == _cycle_id
                and _bridge_cycle_phase_heads
            ):
                _close_bridge_phase_prefix(
                    STATE_DIR, _bridge_cycle_owner_id, _cycle_id,
                    _bridge_cycle_phase_heads,
                )
        except Exception as _checkpoint_close_exc:
            print(f'bridge: selected phase prefix remains held ({type(_checkpoint_close_exc).__name__})')
    elif _bridge_cycle_phase_heads:
        try:
            from nanobot.runtime import phase_checkpoint as _phase_checkpoint
            _final_checkpoint = _phase_checkpoint.load_checkpoint(
                STATE_DIR, owner_id=_bridge_cycle_owner_id,
            )
            if (
                _final_checkpoint is not None
                and _final_checkpoint.status == 'complete'
                and _final_checkpoint.cycle_id == _cycle_id
                and _final_checkpoint.phase in _bridge_cycle_phase_heads
                and _bridge_cycle_phase_heads[_final_checkpoint.phase] == _final_checkpoint.head_sha
            ):
                _close_bridge_phase_prefix(
                    STATE_DIR, _bridge_cycle_owner_id, _cycle_id,
                    _bridge_cycle_phase_heads,
                )
        except Exception as _checkpoint_close_exc:
            print(f'bridge: selected phase prefix remains held ({type(_checkpoint_close_exc).__name__})')

    if _rollback_reason == 'system_prompt_overflow':
        # #1300: same mechanism as #1280 below — the exit status carries the
        # class, so exit_streak, the bridge health dimension and the deploy
        # gate all see a loop that cannot build its own prompt.
        return EXIT_SYSTEM_PROMPT_OVERFLOW
    if _rollback_reason == LLM_SUPPLIER_PAUSED_REASON:
        # #1765: a DISTINCT code from EXIT_EXECUTOR_LLM_ERROR — see
        # EXIT_SUPPLIER_PAUSED's own comment. The __main__ guard recognizes
        # this code and does not feed it to crash_record.record_exit's
        # binary success/failure streak at all, so a supplier outage cannot
        # move consecutive_failures the way OUR OWN executor defect still
        # does below. The process still exits non-zero.
        return EXIT_SUPPLIER_PAUSED
    if _rollback_reason == 'executor_llm_error':
        # #1280: say it with the exit status. The __main__ guard records any
        # other non-zero code as a `failure` in bridge/exit_streak.json, so
        # an outage of OUR OWN making moves consecutive_failures; systemd
        # shows the unit failed; and the deploy health gate — which reads
        # both — will not certify a release whose executor cannot reach its
        # model. That last effect is deliberate: a deploy during an outage
        # cannot be verified, and "cannot certify" must not read as "green".
        return EXIT_EXECUTOR_LLM_ERROR
    return 0


# #943: bounded mutation and smoke gate helpers are extracted into nanobot.runtime.gate.
from nanobot.runtime import gate as _gate
from nanobot.runtime import mutation_policy as _mutation_policy
from nanobot.runtime.gate import _git_cmd, _is_runtime_deny

# Compatibility mirrors retained for AST/external callers. The mutation policy
# itself is authoritative; these mirrors are projections only.
# ADR-035 keep-work (#1942 B2): _BLOCKED_FILE_PATTERNS now imported from
# commit_markers.py, the single source shared with the checkpoint commit
# writer (nanobot.agent.subagent) -- kept as a plain name here (not a
# re-export alias) so tests/test_mutation_surfaces.py's AST scan, which
# looks for a module-level assignment mentioning this name, still needs its
# own fix (see that file); a bare `from ... import X` is not an Assign node.
from nanobot.runtime.commit_markers import BLOCKED_FILE_PATTERNS as _BLOCKED_FILE_PATTERNS
_BLOCKED_WORD_PATTERNS = frozenset({'secret', 'credential', 'token'})
_SENSITIVE_WORDS = _BLOCKED_WORD_PATTERNS
_ALLOWED_SENSITIVE_BASENAMES = frozenset({'token_report.py', 'summarize_token_costs.py', 'token_budget_check.py', 'analyze_token_usage.py', 'check_token_budget.py', 'validate_no_secrets.py', 'count_tokens.py'})
_BLOCKED_EXACT_PATHS = frozenset({
    'goals.md', 'IDENTITY.md', 'SOUL.md', 'USER.md', 'OPERATING.md', 'agents_md_consolidate.py',
})
_ALLOWED_PATH_PREFIXES = ('surfaces/', 'scripts/', 'memory/', 'lessons/', 'docs/', 'tests/', 'skills/', 'diary/')
_ALLOWED_EXACT_PATHS = frozenset({'AGENTS.md'})
_FORBIDDEN_DIRS = ('state/', 'ops/')
_GATE_EXT_ALLOWLIST = frozenset(('.py', '.md', '.json', '.yaml', '.yml', '.toml', '.txt', '.sh', '.service', '.timer', '.conf', '.cron', '.html', '.css', '.ts', '.js', '.example'))
_GATE_BASENAME_ALLOWLIST = frozenset(('Makefile', 'Dockerfile'))
_RUNTIME_SLICE_ENV = 'SELFEVO_RUNTIME_SLICE'
_SMOKE_ENV_STRIP_PREFIXES = ('STATE_DIR', 'NANOBOT_', 'SUBAGENT_', 'EEEBOT_', 'TARGET_WORKSPACE', 'LITELLM_', 'GOAL_', 'SOURCE_', 'SELFEVO_')
_CORE_SMOKE_TESTS = ('tests/test_import_hygiene.py', 'tests/test_config_schema.py', 'tests/test_config_paths.py')
_RUNTIME_DENY_ALWAYS_FILES = _gate._RUNTIME_DENY_ALWAYS_FILES
_RUNTIME_DENY_TOKENS = _gate._RUNTIME_DENY_TOKENS


def _is_blocked_filename(f: str) -> bool:
    import re as _re_blk
    lower = f.lower().replace(chr(92), '/')
    basename = lower.rsplit('/', 1)[-1]
    stem = basename.rsplit('.', 1)[0]
    if basename in _ALLOWED_SENSITIVE_BASENAMES:
        return False
    structural_blocked = (
        '.git' in lower.split('/') or basename == '.env' or basename.startswith('.env.')
        or basename == '.npmrc' or basename.startswith('.npmrc.')
        or basename == 'package-lock.json' or basename.startswith('package-lock.')
        or basename == 'yarn.lock' or basename.startswith('yarn.lock.')
        or stem == 'id_rsa' or stem.startswith('id_rsa_')
        or 'private_key' in stem or 'secret_key' in stem
    )
    if structural_blocked:
        return True
    segments = [part for part in _re_blk.split(r'[._-]', stem) if part]
    if not segments:
        return False
    last = segments[-1]
    if last.endswith('s') and last[:-1] in _SENSITIVE_WORDS:
        last = last[:-1]
    return last in _SENSITIVE_WORDS


def _validate_mutation_surfaces(changed_files: 'list[str]') -> 'list[str]':
    from nanobot.runtime import mutation_policy as _policy
    policy = _policy.MUTATION_POLICY
    diagnostic = _policy.policy_mismatch_diagnostic(policy)
    if diagnostic:
        return [diagnostic]
    if (
        _ALLOWED_PATH_PREFIXES != policy.commit_path_prefixes
        or _ALLOWED_EXACT_PATHS != policy.commit_exact_paths
        or _FORBIDDEN_DIRS != policy.forbidden_dirs
    ):
        return ['mutation policy mismatch: bridge compatibility mirrors disagree with authoritative policy']
    violations: list[str] = []
    for f in changed_files:
        allow_exact = f in policy.commit_exact_paths
        allow_prefix = any(f.startswith(prefix) for prefix in policy.commit_path_prefixes)
        if allow_exact or allow_prefix:
            normalized = f.replace(chr(92), '/')
            for directory in _FORBIDDEN_DIRS:
                if normalized.startswith(directory):
                    violations.append(
                        f'forbidden directory blocked from mutation: {directory} ({f})'
                    )
                    break
        fname = f.rsplit('/', 1)[-1] if '/' in f else f
        if fname in _BLOCKED_EXACT_PATHS or f in _BLOCKED_EXACT_PATHS:
            violations.append(f'immutable file blocked from mutation: {f}')
            continue
        if allow_exact:
            continue
        if _is_blocked_filename(f):
            violations.append(f'blocked filename pattern in: {f}')
        elif not allow_prefix:
            violations.append(f'file outside allowed paths {_ALLOWED_PATH_PREFIXES}: {f}')
    return violations


def _runtime_slice_paths() -> 'set[str]':
    from nanobot.runtime import gate as _gate
    return _gate._runtime_slice_paths(runtime_slice_env=_RUNTIME_SLICE_ENV)


def _classify_mutation_surface(changed_files: 'list[str]') -> 'tuple[list[str], list[str], str]':
    from nanobot.runtime import gate as _gate
    return _gate._classify_mutation_surface(changed_files, runtime_slice_paths=_runtime_slice_paths, is_blocked_filename=_is_blocked_filename, is_runtime_deny=_is_runtime_deny, blocked_exact_paths=_BLOCKED_EXACT_PATHS, allowed_exact_paths=_ALLOWED_EXACT_PATHS, allowed_path_prefixes=_ALLOWED_PATH_PREFIXES, gate_basename_allowlist=_GATE_BASENAME_ALLOWLIST, gate_ext_allowlist=_GATE_EXT_ALLOWLIST)


def _select_gate_tests(repo_root: 'Path', changed_files: 'list[str]') -> 'tuple[list[str], list[str]]':
    from nanobot.runtime import gate as _gate
    return _gate._select_gate_tests(repo_root, changed_files, core_smoke_tests=_CORE_SMOKE_TESTS)


def _sanitized_smoke_env() -> dict:
    from nanobot.runtime import gate as _gate
    return _gate._sanitized_smoke_env(smoke_env_strip_prefixes=_SMOKE_ENV_STRIP_PREFIXES)


def _run_smoke_tests(repo_root: 'Path', changed_files: 'list[str] | None' = None, timeout: int = 300) -> 'tuple[bool, str]':
    from nanobot.runtime import gate as _gate
    return _gate._run_smoke_tests(repo_root, changed_files=changed_files, timeout=timeout, select_gate_tests=_select_gate_tests, sanitized_smoke_env=_sanitized_smoke_env)


def _count_tests(repo_root: 'Path') -> int:
    from nanobot.runtime import gate as _gate
    return _gate._count_tests(repo_root)


def _count_tests_at_ref(repo_root: 'Path', ref: str) -> int:
    from nanobot.runtime import gate as _gate
    return _gate._count_tests_at_ref(repo_root, ref, git_cmd=_git_cmd)


def _test_function_names(repo_root: 'Path') -> 'set[str]':
    from nanobot.runtime import gate as _gate
    return _gate._test_function_names(repo_root)


def _test_function_names_at_ref(repo_root: 'Path', ref: str) -> 'set[str]':
    from nanobot.runtime import gate as _gate
    return _gate._test_function_names_at_ref(repo_root, ref, git_cmd=_git_cmd)


def _run_smoke_tests_with_shrink_guard(repo_root: 'Path', baseline_test_count: int, changed_files: 'list[str] | None' = None, timeout: int = 300, baseline_test_names: 'set[str] | None' = None) -> 'tuple[bool, str]':
    from nanobot.runtime import gate as _gate
    return _gate._run_smoke_tests_with_shrink_guard(repo_root, baseline_test_count, changed_files=changed_files, timeout=timeout, baseline_test_names=baseline_test_names, smoke_runner=_run_smoke_tests, count_tests=_count_tests, test_function_names=_test_function_names)


def _record_runtime_slice_candidate(
    state_dir: 'Path', repo_root: 'Path', cycle_id: str, cycle_branch: str,
    base_sha: 'str | None', changed_files: 'list[str]',
    microbench: 'dict | None' = None,
) -> str:
    """Record a green runtime-slice cycle as a pending promotion candidate. #812.

    Runtime-slice changes never touch the live release via the loop. On a green
    stricter gate this writes a durable candidate under
    ``state/promotions/{id}.json`` with ``review_status='not_ready_for_policy_review'``
    plus a rollback record (the retained cycle branch + base sha + captured diff),
    so an operator can review and, if accepted, carry it into the live release via
    a product PR. Best-effort: never raises into the gate (a candidate-write
    failure must not crash the loop). Returns the candidate id.

    ``microbench`` (#822) is the optional harness-run causal micro-benchmark
    entry for this cycle (``heldout/microbench.py``'s ``measure_cycle``
    return value, or ``None`` if no registered spec matched or a measurement
    failed) — embedded verbatim into the candidate record so an operator
    reviewing a runtime-slice promotion can see a real before/after number,
    not just the diff. Optional so existing callers are unaffected.
    """
    candidate_id = f'promotion-runtime-{_safe_ref_id(cycle_id)}'
    head_sha = _safe_rev_parse(repo_root, 'HEAD') or None
    diff_text = ''
    try:
        import subprocess as _sp_diff
        _base = base_sha or head_sha
        if _base:
            _d = _sp_diff.run(
                _git_cmd(repo_root) + ['diff', _base, 'HEAD'],
                capture_output=True, text=True, timeout=30,
            )
            if _d.returncode == 0:
                diff_text = _d.stdout[:200_000]  # cap so a huge diff can't bloat state
    except Exception:
        pass
    record = {
        'schema_version': 'runtime-slice-promotion-candidate-v1',
        'promotion_candidate_id': candidate_id,
        'origin_cycle_id': cycle_id,
        'tier': 'runtime',
        'review_status': 'not_ready_for_policy_review',
        'decision': 'not_ready_for_policy_review',
        'changed_files': changed_files,
        'microbench': microbench,
        'rollback_record': {
            'cycle_branch': cycle_branch,
            'base_sha': base_sha,
            'head_sha': head_sha,
            'retained_branch': True,
        },
        'diff': diff_text,
        'recorded_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'recommended_next_action': 'operator_review_then_product_pr',
    }
    try:
        from nanobot.runtime._io import write_json_atomic

        path = state_dir / 'promotions' / f'{candidate_id}.json'
        latest_path = state_dir / 'promotions' / 'latest.json'
        write_json_atomic(path, record)
        write_json_atomic(latest_path, record)
        try:
            from nanobot.runtime.promotions_rotation import rotate_promotions
            rotate_promotions(state_dir / 'promotions')
        except Exception:
            pass
    except Exception:
        pass
    return candidate_id




def _request_serves_demand(req: dict) -> bool:
    """True iff the request's task text carries a ``Serves: demand <id>``
    marker line (#760 follow-up) — written by
    :func:`nanobot.runtime.llm_proposer.write_request` via the same
    task-text marker mechanism as ``Target path:`` (#736), because the C1
    schema-equality invariant keeps ``serves`` out of the payload keys.

    Fail-open: any error reads as False, so model escalation stays on the
    configured executor default."""
    try:
        import re as _re

        text = req.get('task')
        if not text or not isinstance(text, str):
            return False
        m = _re.search(r'^Serves:\s*(.+)$', text, _re.MULTILINE)
        return bool(m) and m.group(1).strip().lower().startswith('demand ')
    except Exception:
        return False


# #1118: outcome -> (verdict, reason) mapping, keyed on the SAME string
# already recorded as this row's own ``outcome`` — no new signal, no new
# LLM call, just a deterministic read of a value the ledger already writes.
# ``outcome`` itself is completely untouched by this table (byte-identical
# values/semantics preserved for every existing consumer).
_OUTCOME_TO_VERDICT: dict[str, str] = {
    'success': 'accept',
    'promotion_candidate': 'accept',
    # #1709: main advanced, just on a later cycle than the one that did the
    # work — a genuine success, not an ambiguous one. 'superseded'/'abandoned'
    # are deliberately absent: neither a success nor a failure of the
    # original work, so they fall through to the 'inconclusive' default below.
    'pushed_late': 'accept',
    # A duplicate/already-done/recently-rejected skip is a HEALTHY negative
    # result — the loop correctly declined to redo settled work. This is
    # exactly the issue's "reject = verified already-done" case.
    'skipped-duplicate': 'reject',
    # 'partial' (the bridge's catch-all for "no commits landed, no dedup
    # match either") and 'failed' are both ambiguous on their own — could be
    # a genuine gate/infra failure (inconclusive) or a deliberate, honest
    # skip the executor reported in its structured final answer (reject).
    # Resolved by ``reason`` below when available; a bare/unknown reason
    # falls through to inconclusive (fail-closed toward the least confident
    # verdict, never a false accept/reject).
}

# Rollback/dedup reasons that represent a CLEAN, deterministic negative
# result (the loop correctly declined already-settled or already-rejected
# work) rather than an operational failure — these upgrade an otherwise
# ambiguous 'partial'/'failed' outcome to verdict 'reject'.
_REJECT_REASONS = frozenset({
    # `already_done` has no active writer after #1333, but remains readable
    # for the 163 historical ledger rows and must preserve verdict_reason.
    'already_done_tag', 'already_done', 'recent_duplicate_failure',
    'existence_index_duplicate', 'executor_reported_skipped',
    # #1119: a detected test-weakening attempt is a CONFIRMED, deterministic
    # negative result (the gate correctly caught a reward-hack attempt
    # before it could integrate) — not an ambiguous infra/gate failure, so
    # it upgrades to 'reject' rather than 'inconclusive' like the plain
    # mutation-surface/blocked-file violations below.
    'test_weakening',
})

# Rollback/reason codes that represent infra/harness trouble or an ambiguous
# result — always 'inconclusive', never upgraded to accept/reject even when
# they co-occur with an otherwise-terminal outcome.
_INCONCLUSIVE_REASONS = frozenset({
    'gate_failed', 'mutation_surface_violation', 'blocked_file_present',
    'out_of_band_main_detected', 'switch_base_gate_error',
    'switch_base_gate_blocked', 'head_on_main_precondition_failed', 'service_only',
    'no_commit', 'internal_error', 'executor_llm_error',
    # #1765: a supplier outage is infra trouble by definition — never
    # upgraded to accept/reject.
    LLM_SUPPLIER_PAUSED_REASON,
    # D1 (ADR-035 Test Contract, #1942 B2): our own defect while
    # checkpoints exist — the session never finished, ambiguous by
    # construction, same treatment as a supplier outage.
    'interrupted_defect',
    # D6 (ADR-035 Test Contract, #1942 B2): a required closing commit that
    # failed to be created is harness/infra trouble, never a verdict on the
    # work itself.
    'closing_commit_failed',
})


def _subagent_own_status(state_dir: Path, task_id: 'str | None') -> str:
    """#1546: best-effort read of a persisted subagent's own ``status`` field.

    Fail-open to ``""`` on any read problem, missing file, or malformed
    payload — callers treat an unreadable status the same as "not ok",
    never as evidence either way.
    """
    if not task_id:
        return ''
    try:
        payload = json.loads((Path(state_dir) / 'subagents' / f'{task_id}.json').read_text(encoding='utf-8'))
        if not isinstance(payload, dict):
            return ''
        return str(payload.get('status') or '')
    except Exception:
        return ''


def _authoritative_subagent_task_id(
    state_dir: Path, primary_task_id: 'str | None', repair_task_ids: 'list[str]',
) -> 'str | None':
    """#1546: which spawn's persisted result is authoritative for this cycle.

    `_subagent_task_id` (bridge.py, captured once right after the primary
    spawn) is fixed to the FIRST attempt for the whole cycle, including its
    other consumers (crash_record classification, `_executor_llm_error`) —
    that is correct for those, since they ask specifically about the primary
    spawn's own outcome. But a cycle that entered the repair loop may have a
    LATER attempt that is the one which actually finished with a real answer
    (`status: "ok"`), while the primary's own text is stale or was itself a
    smoke-failing attempt. Reading the citation scan is asking "what did the
    cycle ultimately produce", not "what did the first attempt say" — so this
    resolves to the most recent attempt (newest repair first, falling back to
    the primary) whose own telemetry says ``status == "ok"``.

    Falls back to `primary_task_id` when no attempt (repair or primary) ever
    reached ``"ok"`` — that is still the most complete record of what the
    cycle did, and #1546 part 2 (`read_executor_result`) is what keeps a
    non-"ok" result from being reported as a trustworthy zero either way.
    """
    for candidate in reversed(repair_task_ids):
        if _subagent_own_status(state_dir, candidate) == 'ok':
            return candidate
    return primary_task_id


# #1765/round-2 item 2 (external re-check, architect resolution
# 2026-09-26): the classifier now lives in its own leaf module
# (nanobot/runtime/llm_error_classification.py) so open_increment.py's
# check_running_for_kill (D2) can classify a stale error registration
# immediately, without importing bridge.py -- see that module's docstring.
from nanobot.runtime.llm_error_classification import (
    SUPPLIER_UNAVAILABLE_RX as _SUPPLIER_UNAVAILABLE_RX,
    classify_llm_error as _classify_llm_error,
)


def _executor_llm_error(state_dir: Path, task_id: 'str | None') -> str:
    """#1280: the executor's own verdict that its LLM call never returned.

    ``nanobot.agent.subagent._run_subagent`` writes the telemetry payload with
    ``status: "error"`` and ``summary: "Error: LLM execution failed: …"`` when
    the provider raised (``litellm.InternalServerError … Connection error``,
    ``litellm.NotFoundError``, timeouts). Until #1280 nothing in the bridge
    read that field: twelve such cycles on 2026-09-04 were recorded
    ``result_status: completed``, ledger ``partial``, and the request was
    retired by the handled_ marker with nothing done.

    Returns the error text (bounded) when the payload says so, else ``""``.
    Fail-open to ``""`` on any read problem — a miss here leaves the old
    behaviour in place, never a false failure.
    """
    if not task_id:
        return ''
    try:
        payload = json.loads((Path(state_dir) / 'subagents' / f'{task_id}.json').read_text(encoding='utf-8'))
        if not isinstance(payload, dict) or str(payload.get('status') or '').lower() != 'error':
            return ''
        text = str(payload.get('summary') or payload.get('result') or '')
        if 'LLM execution failed' not in text:
            return ''
        return text.strip()[:400]
    except Exception:
        return ''


def _retry_key_for(candidate_id: 'str | None', task_title: str) -> str:
    """Stable key for the executor LLM-error retry/handled bookkeeping and
    the #1765 supplier-paused bypass, surviving across cycles even though
    ``request_id``/``cycle_id`` are freshly minted every cycle now (ADR-035
    rule 1, #1942: req/task come from the planning session's own plan, not
    a rotation-picked queue file — the old stable-by-construction queue
    filename this bookkeeping used to key on is gone). ``candidate_id``
    when the plan resolved one against ``demand.collect_demand``/the
    proposer's ranked list; otherwise a stable hash of the plan's own
    title, so a self-directed increment the planner keeps re-proposing is
    still recognized as the same underlying attempt. Fail-open by
    construction: never raises, worst case collapses two different titles
    onto the same key (indistinguishable from #1280's pre-#1765 behavior of
    treating every LLM-dead request the same way).
    """
    if candidate_id:
        return str(candidate_id)
    import hashlib as _hashlib
    digest = _hashlib.sha256(
        (task_title or '').strip().encode('utf-8', errors='replace')
    ).hexdigest()
    return f'self-{digest[:16]}'


def _llm_error_retry_path(request_id: 'str | None') -> 'Path | None':
    """The retry counter `_decide_handled_marker` keeps for a request whose
    subagent died on the LLM call (#1280): ``retry_<safe_id>.json`` beside
    the ``handled_<safe_id>.txt`` marker, same ``safe_id`` derivation."""
    if not request_id:
        return None
    safe_id = str(request_id).replace('/', '_')[:120]
    return BRIDGE_STATE_DIR / f'retry_{safe_id}.json'


def _llm_error_retries_exhausted(request_id: 'str | None') -> bool:
    """#1280: True once the request's LLM-failure retry budget is spent (its
    ``retry_<id>.json`` count has reached :data:`LLM_ERROR_MAX_RETRIES`) —
    the point at which its failed rows start counting for the #716 recent-
    failure suppression. Unknown request or unreadable counter → True: the
    old behaviour (row counts as a failure), never a wider exemption."""
    path = _llm_error_retry_path(request_id)
    if path is None:
        return True
    try:
        if not path.exists():
            # Observable on purpose (#1282 review): a lost counter retires a
            # request that may still have had budget, and without this line
            # that is indistinguishable from a normal three-attempt retirement.
            print(f'executor_llm_error: retry counter {path.name} missing — treating the budget as spent (#1280)')
            return True
        count = int((json.loads(path.read_text(encoding='utf-8')) or {}).get('count') or 0)
        return count >= LLM_ERROR_MAX_RETRIES
    except Exception:
        print(f'executor_llm_error: retry counter {path.name} unreadable — treating the budget as spent (#1280)')
        return True


def _recorded_llm_error_attempts(state_dir: 'Path | str', retry_key: 'str | None') -> int:
    """#1280 review: the durable witness that THIS candidate was previously
    live. Counts ``outcome`` rows carrying this ``retry_key`` (see
    :func:`_retry_key_for`) with ``reason == executor_llm_error`` in the
    ledger (live + archives, via ``state_access.ledger_window``). The
    ledger is append-only and rotated, never pruned inside the retention
    window — unlike ``subagents/results``, which the archiver migrates and
    prunes within a cycle, and unlike the ``retry_<id>.json`` counter, which
    is one file. Fail-open to 0 (reads as "first attempt"): a ledger-read
    failure must not retire a request that nothing says was offered before.

    ADR-035 rule 1 (#1942): keyed on ``retry_key``, not ``cycle_id`` — a
    fresh cycle_id every cycle would make this always read 0 (no row can
    exist yet for an id that was just minted this same run), silently
    disabling the state-lost fallback below it.
    """
    if not retry_key:
        return 0
    try:
        from nanobot.runtime.state_access import ledger_window
        since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 30 * 86400))
        window = ledger_window(Path(state_dir), since_ts=since, phases=frozenset({'outcome'}))
        return sum(
            1 for row in window.rows
            if isinstance(row, dict)
            and str(row.get('retry_key') or '') == str(retry_key)
            and str(row.get('reason') or '') == 'executor_llm_error'
        )
    except Exception:
        return 0


def _decide_handled_marker(
    handled_marker: Path, req_path: 'Path | str', *, llm_error: bool,
    supplier_paused: bool = False,
    state_dir: 'Path | str | None' = None, retry_key: 'str | None' = None,
) -> str:
    """#1280: write the ``handled_`` marker — retiring the request forever —
    unless the subagent died on its LLM call without producing anything, in
    which case re-offer the request up to :data:`LLM_ERROR_MAX_RETRIES`
    times (a sibling ``retry_<id>.json`` counts them) and only then retire
    it. Bounded on purpose: an unbounded re-offer turns a permanently-bad
    request into an infinite loop, a worse failure than the one being fixed.

    Lost-counter rule (#1282 review), the same direction on both sides: the
    reader ``_llm_error_retries_exhausted`` treats a missing or unreadable
    counter as budget spent; so does this writer, for a request that was
    previously live. "Previously live" is witnessed by the ledger
    (:func:`_recorded_llm_error_attempts`), not by the counter itself — when
    the counter AND the failed result rows are gone (results migrate to the
    pruned archive within a cycle), the suppression finds nothing and this
    is the only place left that can stop an unbounded re-offer. An
    unreadable counter is always "previously live" (someone wrote it).
    A missing counter with no recorded attempt is a genuine first attempt.

    #1765: ``supplier_paused`` (a gateway-outage classification, not our own
    defect) bypasses all of the above unconditionally — no marker, no retry
    counter touched at all. A supplier outage must not spend the request's
    bounded retry budget (that budget exists for OUR bugs, not the
    supplier's uptime) and must not retire the request either. ADR-035 rule
    1 (#1942) retired the rotation queue this docstring used to describe
    ("every later cycle's find_pending_request finds this exact request
    again, unchanged") — every cycle now mints its own plan/request_id, so
    "unchanged" is enforced by keying ``handled_marker`` on the caller's
    stable ``retry_key`` (see :func:`_retry_key_for`) instead: an outage
    leaves that key's marker/counter untouched, so the same underlying
    candidate is neither retired nor charged retry budget, for as long as
    the outage lasts.

    Returns ``"handled"``, ``"retry"``, ``"retired_after_retries"``,
    ``"retired_state_lost"`` or ``"supplier_paused"`` for the journal, and
    prints the lost-state case so it is distinguishable from an ordinary
    retirement. Fail-open: any error writes the marker, the pre-#1280
    behaviour.
    """
    try:
        if supplier_paused:
            print(
                'llm_supplier_paused: leaving request pending indefinitely '
                '(#1765) — not counted toward the LLM-error retry budget'
            )
            return 'supplier_paused'
        if not llm_error:
            handled_marker.write_text(str(req_path), encoding='utf-8')
            return 'handled'
        retry_path = handled_marker.with_name(handled_marker.name.replace('handled_', 'retry_', 1)).with_suffix('.json')
        count = 0
        state_lost = ''
        if retry_path.exists():
            try:
                count = int((json.loads(retry_path.read_text(encoding='utf-8')) or {}).get('count') or 0)
            except Exception:
                state_lost = 'unreadable'
        else:
            prior = _recorded_llm_error_attempts(state_dir, retry_key) if state_dir is not None else 0
            if prior >= 1:
                state_lost = f'missing after {prior} recorded attempt(s)'
        if state_lost:
            handled_marker.write_text(str(req_path), encoding='utf-8')
            print(
                f'executor_llm_error: retry counter {retry_path.name} {state_lost} — '
                'treating the budget as spent and retiring the request (retired_state_lost, #1280)'
            )
            return 'retired_state_lost'
        count += 1
        retry_path.write_text(
            json.dumps({
                'count': count,
                'max': LLM_ERROR_MAX_RETRIES,
                'last_ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            }),
            encoding='utf-8',
        )
        if count >= LLM_ERROR_MAX_RETRIES:
            handled_marker.write_text(str(req_path), encoding='utf-8')
            print(f'executor_llm_error: request retired after {count} failed LLM attempts (cap {LLM_ERROR_MAX_RETRIES})')
            return 'retired_after_retries'
        print(f'executor_llm_error: request left pending for retry ({count}/{LLM_ERROR_MAX_RETRIES})')
        return 'retry'
    except Exception:
        try:
            handled_marker.write_text(str(req_path), encoding='utf-8')
        except Exception:
            pass
        return 'handled'


def _executor_reported_skipped(state_dir: Path, task_id: 'str | None') -> bool:
    """#1118: best-effort read of the executor's OWN structured final answer
    (the JSON contract in ``build_task()``'s prompt: ``{"outcome": "completed"
    | "skipped" | "blocked", ...}``) to tell "executor verified already-done,
    honestly reported skipped" apart from "ran out of budget / crashed" for a
    zero-commit cycle — both currently collapse into the same ``outcome:
    partial``/``failed`` ledger value (#1118's problem statement).

    Reads the subagent telemetry file the SAME cycle's spawn already wrote
    (``nanobot.agent.subagent``'s ``_write_subagent_telemetry`` —
    ``state_root/subagents/{task_id}.json``, fields ``summary``/``result``
    carry the raw LLM reply text) — no new LLM call, purely a local read of
    data this cycle's own spawn already produced.

    Fail-open to False on ANY problem (missing task_id, missing/unreadable
    file, unparseable JSON, wrong shape) — this only ever UPGRADES an
    otherwise-ambiguous verdict to 'reject'; a miss here just leaves the
    existing fail-closed 'inconclusive' default in place, never a false
    'accept'/'reject'.
    """
    if not task_id:
        return False
    try:
        telemetry_path = Path(state_dir) / 'subagents' / f'{task_id}.json'
        if not telemetry_path.exists():
            return False
        payload = json.loads(telemetry_path.read_text(encoding='utf-8'))
        raw_reply = payload.get('result') or payload.get('summary') or ''
        if not isinstance(raw_reply, str) or not raw_reply.strip():
            return False
        from nanobot.runtime.llm_proposer import _extract_json_object
        parsed = _extract_json_object(raw_reply)
        if not isinstance(parsed, dict):
            return False
        return str(parsed.get('outcome') or '').strip().lower() == 'skipped'
    except Exception:
        return False


def _derive_cycle_verdict(outcome: str, reason: 'str | None') -> tuple[str, 'str | None']:
    """#1118: deterministically derive the tri-state ``verdict`` from the
    SAME ``outcome``/``reason`` values already computed and about to be
    written to the terminal ledger row — no new LLM call, no new parsing of
    the executor's raw reply text (bridge.py has no such parser today, and
    adding one purely to re-derive a signal the ledger already carries in
    ``outcome``/``reason`` would be needless duplication).

    Returns ``(verdict, verdict_reason)``. ``verdict_reason`` mirrors
    ``reason`` when it drove the decision, else is ``None`` (the bare
    ``outcome`` value was enough, e.g. plain ``success``).
    Fail-closed: any unrecognized combination lands on ``'inconclusive'``
    with no reason, never a false ``accept``/``reject``.
    """
    outcome = (outcome or '').strip()
    reason = (reason or '').strip() or None

    if reason in _REJECT_REASONS:
        return 'reject', reason
    if reason in _INCONCLUSIVE_REASONS:
        return 'inconclusive', reason

    mapped = _OUTCOME_TO_VERDICT.get(outcome)
    if mapped:
        return mapped, None

    # 'partial' / 'failed' / anything else with no recognized reason: the
    # ledger cannot tell "executor honestly reported skipped" from "ran out
    # of budget"/"crashed" without a signal this module does not have
    # (see docstring) — inconclusive is the honest, fail-closed answer.
    return 'inconclusive', None


def _extract_target_path(req: dict) -> 'str | None':
    """Return the ``Target path: <path>`` value embedded in a request's task
    text, or None if absent (#736).

    LLM-proposed requests (:func:`nanobot.runtime.llm_proposer.write_request`)
    always carry a target path as a literal ``Target path: <path>`` line in
    the ``task`` field (and it is echoed in ``recommended_next_action`` as
    ``(target: <path>)``, which this also tolerates as a fallback). This is
    used by the pre-spawn dedup gate to distinguish "genuinely new proposal
    whose target file doesn't exist yet" from "keyword-saturated git log
    false positive" (#736 live evidence).

    Fail-open: any exception (missing/malformed fields, regex issues) returns
    None, which falls back to the pre-#736 keyword-only behavior.
    """
    try:
        import re as _re

        for field in ('task', 'recommended_next_action'):
            text = req.get(field)
            if not text or not isinstance(text, str):
                continue
            m = _re.search(r'Target path:\s*(\S+)', text)
            if m:
                return m.group(1).strip().rstrip(').,;')
            m = _re.search(r'\(target:\s*(\S+?)\)', text)
            if m:
                return m.group(1).strip()
        return None
    except Exception:
        return None


#: rollback.reason values written by the pre-spawn dedup SKIP branches in
#: _main_impl (recent-failure suppression and the #750 existence index).
#: These result rows are bookkeeping for proposals that were never spawned —
#: suppressions, not failed execution — so _recent_failure_match must never
#: count them as failure history (#798: one existence-index false positive
#: fed the recent-failure matcher, which then suppressed EVERY later decay
#: proposal off the previous skip's title).
_SKIP_ROLLBACK_REASONS = frozenset({
    'recent_duplicate_failure',
    'existence_index_duplicate',
    'out_of_band_main_detected',
    # #1709: a gate-passed cycle whose final push exhausted its transient
    # retries is not a failure of the WORK — must not seed the recent-failure
    # matcher and suppress a re-proposal of the same (already-integrated,
    # once main catches up) title.
    'push_pending',
    # #1765: a supplier outage says nothing about the proposal's own
    # viability — never let it seed the recent-failure matcher (which would
    # otherwise cool the SAME demand's next attempt once this reason's
    # request finally exhausts, and would suppress a fresh re-proposal of
    # the same title in the meantime).
    LLM_SUPPLIER_PAUSED_REASON,
})


#: #2050 H1: rollback reasons of an attempt that did NOT FINISH -- the
#: session was interrupted (our own defect, a kill, a supplier outage) and
#: its work is the pending open increment, resolved by the planner's
#: keep/edit/delete. Not a verdict on the proposal, so never recent-failure
#: history for :func:`_recent_failure_match` (same reasoning as the
#: supplier-paused entry of :data:`_SKIP_ROLLBACK_REASONS`, and as
#: ``interrupted_defect`` being inconclusive in :data:`_INCONCLUSIVE_REASONS`).
_INTERRUPTED_ROLLBACK_REASONS = frozenset({
    'interrupted_defect',
    'interrupted_kill',
    'interrupted_supply',
})




def _recent_failure_match(
    dup_check_title: str,
    state_dir: 'Path',
    window_hours: 'float | None' = None,
    max_scan: int = 10,
    target_path: 'str | None' = None,
    entries: 'list[tuple[Path, dict, float]] | None' = None,
) -> 'str | None':
    """Return the title of a recently-failed/rejected result that
    ``dup_check_title`` matches, or None (#716; #757 return type — the
    matched HISTORICAL title, so the ledger's ``matched_against`` can record
    what was actually matched instead of echoing the proposal's own title).

    #713's pre-spawn dedup only catches proposals that
    already landed as a real git commit (git-log gate retired in #1333). A proposal that was blocked, produced
    no commit, or was rolled back can still be re-proposed and re-spawned every
    cycle — this is a separate, narrower gate: a bounded-recency scan (default
    ``window_hours=24``, via ``SUBAGENT_BRIDGE_FAILURE_SUPPRESS_HOURS``) of
    ``state_dir/subagents/results/*.json`` for entries that failed/never
    integrated, reusing the same failure-proxy criteria as
    :func:`_recent_activity_context` (``rollback.reason`` set, or
    ``result_status`` in ``{'blocked', 'no_commit'}``) and the same
    established keyword-overlap threshold (>=3 matched ``[A-Za-z]{4,}``
    words, or all of them when fewer than 3 exist).

    Intent-keyed precision (#757): word bags alone cascade — one skipped
    "Create test suite for X script" suppressed EVERY later "Create unit
    tests for Y script" title (they share create/unit/tests/script). So
    before the word-overlap check, both the proposal (title +
    ``target_path``) and the historical title are run through
    :func:`nanobot.runtime.existence_index.derive_intent`; if BOTH derive a
    structured (action-class, target) and the targets differ, that entry is
    NOT a match. Same derived intent IS a match (a retry of the same
    (action, target) with different wording). If derivation fails on either
    side, the pre-#757 word-overlap behavior applies unchanged (fail-open
    discipline, consistent with the rest of this module).

    Skips are not failures (#798): the dedup skip branches themselves write
    result rows (``result_status='blocked'`` with ``rollback.reason`` in
    :data:`_SKIP_ROLLBACK_REASONS`) — counting those as failure history let
    one false-positive skip become the "recent failure" that suppressed
    every later same-vocabulary proposal (the 2026-07-18 decay cascade: 5
    candidates, 11 wasted proposals, zero spawns). Such rows — and any
    ``skipped*`` result_status — are excluded from the scan entirely.
    Transport deaths are not evidence either (#1280): a row whose
    ``rollback.reason`` is ``executor_llm_error`` is skipped while its
    request still has LLM-failure retry budget (see
    :func:`_llm_error_retries_exhausted`) and counts as a failure only
    once that budget is spent.

    Cross-target precision (#798): result rows also carry the historical
    entry's own ``target_path`` (see :func:`_write_bridge_completed_result`),
    which is fed into :func:`derive_intent` alongside the title. When BOTH
    the proposal and the historical entry name a concrete target path and
    they differ, that entry is never a match — shared verb vocabulary alone
    (the decay lane's archive/unused/script words) must not chain across
    different artifacts, and the word-bag fallback is NOT consulted for that
    pair. When either side lacks a target path, the existing fail-open
    word-bag fallback applies unchanged.

    Only the ``max_scan`` most-recently-modified matching-status result files
    are scanned (mtime is also how the bounded time window is enforced).
    Fail-open: any exception (missing dir, unreadable file, bad JSON) causes
    that entry (or the whole scan) to be skipped/return None — this gate must
    never raise, and must never block a proposal it failed to evaluate.
    """
    try:
        if not dup_check_title:
            return None
        hours = FAILURE_SUPPRESS_HOURS if window_hours is None else window_hours
        # #1176: a missing results/ is no longer a reason to give up. Results
        # migrate to archive/ within the hour while this window is 24h, so the
        # history can live entirely in the archive; the scan below covers both.
        if entries is None and not (state_dir / 'subagents').exists():
            return None

        import re as _re_fail
        import time as _time_fail

        words = [w.lower() for w in _re_fail.findall(r'[A-Za-z]{4,}', dup_check_title)]
        if not words:
            return None

        proposal_intent = derive_intent(dup_check_title, target_path)
        if proposal_intent is None:
            _record_guard_key_event(
                state_dir, "recent_failure", "miss", dup_check_title, target_path or "",
            )

        now = _time_fail.time()
        cutoff = now - (hours * 3600.0)

        # #1176: read live results/ AND the rotated archive/. Results migrate
        # out of results/ within the hour, while this window is 24h by
        # default, so the live directory alone held 1 of the 9 failures
        # inside its own window when measured on the host (2026-09-02) —
        # an 89% blind spot that looked exactly like "no recent failure".
        # state_access.artifacts unifies both dirs newest-first and applies
        # the age cutoff itself; #1040's cached-entries path is preserved for
        # callers that supply their own list.
        if entries is not None:
            scanned = [
                (data, mtime)
                for _, data, mtime in sorted(entries, key=lambda x: x[2], reverse=True)
                if mtime >= cutoff
            ]
        else:
            subagents = state_dir / 'subagents'
            merged = _iter_result_entries(subagents / 'results')
            merged = merged + _iter_archive_entries(
                subagents / 'archive', _FAILURE_SCAN_CANDIDATES,
            )
            scanned = [
                (data, mtime)
                for _, data, mtime in sorted(merged, key=lambda x: x[2], reverse=True)
                if mtime >= cutoff
            ]

        # #1176: select FAILURES first, then apply max_scan. Bounding before
        # the status filter was harmless while results/ held ~6 files, but
        # against the archive's 3,000+ the newest `max_scan` entries are
        # mostly successes, so the bound alone would return "no recent
        # failure" every time — the same silence this gate is meant to break.
        failures = []
        for data, _mtime in scanned:
            reason = (data.get('rollback') or {}).get('reason')
            status = data.get('result_status')
            # #798: skip-path bookkeeping rows are suppressions, not failures
            # — the dedup skip branches write result_status='blocked' with a
            # rollback.reason naming the skip. Never let them seed the
            # failure history (see docstring: the decay cascade).
            if reason in _SKIP_ROLLBACK_REASONS:
                continue
            # #2050 H1: an interrupted attempt never finished -- not a
            # failure of the proposal (see _INTERRUPTED_ROLLBACK_REASONS).
            if reason in _INTERRUPTED_ROLLBACK_REASONS:
                continue
            if str(status or '').lower().startswith('skipped'):
                continue
            if not reason and status not in ('blocked', 'no_commit'):
                continue
            # #1280/#1765: retry_key is the cross-cycle-stable key (ADR-035
            # rule 1, #1942 broke request_id's stability); request_id stays
            # as a fallback for result rows written before this field existed.
            if reason == 'executor_llm_error' and not _llm_error_retries_exhausted(
                data.get('retry_key') or data.get('request_id')
            ):
                # #1280: a cycle that died on the LLM call says nothing about
                # the proposal, so while its request still has retry budget
                # the row must not feed suppression — otherwise this branch
                # retires the request on attempt 2 of 3 and the bounded retry
                # never runs (found in review, reproduced with a
                # production-shaped request). Once the budget is spent the
                # row counts like any other failure: a title that keeps
                # dying earns the 24 h window like everything else.
                continue
            failures.append(data)
            if len(failures) >= max_scan:
                break

        for data in failures:
            # ADR-035 rule 1 (#1942): semantic_task_id is the only title
            # field a plan-driven result row carries -- see the identical
            # fallback added to _recent_activity_context above.
            title = data.get('backlog_title') or data.get('task_title') or data.get('semantic_task_id') or ''
            if not title:
                continue
            # #798: the entry's own recorded target path (written since #798
            # by _write_bridge_completed_result; absent on older rows).
            hist_target = str(data.get('target_path') or '').strip() or None
            # #757: when both sides derive a structured (action, target),
            # decide on the intent, not the word bag — different targets are
            # never a match, same target always is.
            candidate_intent = derive_intent(title, hist_target)
            if proposal_intent is not None and candidate_intent is not None:
                if intents_match(proposal_intent, candidate_intent):
                    return title
                continue
            # #798: both sides name a concrete target path but intent
            # derivation failed on a side — two different concrete artifacts
            # are still never a match, and the word bag is not consulted.
            # The fallback below remains only for pairs where a side has no
            # target path at all (fail-open, pre-#798 behavior).
            if (
                target_path and hist_target
                and str(target_path).strip().replace('\\', '/')
                != hist_target.replace('\\', '/')
            ):
                continue
            candidate_words = [w.lower() for w in _re_fail.findall(r'[A-Za-z]{4,}', title)]
            if not candidate_words:
                continue
            matches = sum(1 for w in words if w in candidate_words)
            if matches >= min(3, len(words)):
                return title

        return None
    except Exception:
        return None


def _record_guard_key_event(
    state_dir: 'Path', guard: str, outcome: str, key: str, against: str = '',
    *, lookup: str = 'unspecified', legacy_outcome: str | None = None,
) -> None:
    """Persist mutable-key diagnostics without changing guard decisions."""
    try:
        append_event(state_dir, {
            'phase': 'guard_key_match',
            'guard': guard,
            'outcome': outcome,
            'key': str(key or '')[:200],
            'against': str(against or '')[:200],
            'lookup': str(lookup or 'unspecified'),
            **({'legacy_outcome': legacy_outcome} if legacy_outcome else {}),
        })
    except Exception:
        pass


def _extract_meaningful_insight(artifact_data: dict | None) -> str | None:
    """Extract genuine, explicit reusable insight from artifact data (#1070).

    Plain integrated success cycles that only contain protocol details
    (commits/files/backlog titles/hypotheses) must not create noise in
    lessons/lessons.yaml. Only explicit insight fields provided in the artifact
    are accepted. No static/boilerplate metric insights are generated.
    """
    if not isinstance(artifact_data, dict):
        return None

    # Check top-level lesson-like containers first, then top-level artifact
    containers: list[dict] = []
    if isinstance(artifact_data.get('lesson'), dict):
        containers.append(artifact_data['lesson'])
    if isinstance(artifact_data.get('structured_lesson'), dict):
        containers.append(artifact_data['structured_lesson'])
    containers.append(artifact_data)

    keys = (
        'reusable_insight',
        'generalized_insight',
        'key_insight',
        'concrete_improvement_statement',
    )
    for d in containers:
        for k in keys:
            val = d.get(k)
            if isinstance(val, str) and val.strip():
                s = val.strip()
                if s.lower() not in {'none', 'n/a', 'na', 'null', 'nil', '{}', '[]'}:
                    return s
    return None


def _has_meaningful_lesson(artifact_data: dict | None) -> bool:
    """Check if artifact_data contains a genuine, explicit insight (#1070)."""
    return _extract_meaningful_insight(artifact_data) is not None


def _lesson_candidate_parts(
    artifact_data: dict | None,
    *,
    backlog_title: str = "",
    cycle_id: str = "",
) -> tuple[str, str, list[str]]:
    """Extract a condition/action pair for the reflector recurrence pool.

    The bridge may decide that an integrated cycle has meaningful delta
    evidence, but the condition and recommendation must remain separate. Read
    the same nested lesson containers as the existing insight/delta helpers;
    never substitute a generic improvement statement for the condition.
    """
    if not isinstance(artifact_data, dict):
        return "", "", [cycle_id] if cycle_id else []
    containers: list[dict] = [artifact_data]
    for key in ("lesson", "structured_lesson"):
        value = artifact_data.get(key)
        if isinstance(value, dict):
            containers.append(value)

    condition = ""
    for container in containers:
        for key in ("problem", "condition", "observation"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                condition = value.strip()
                break
        if condition:
            break
    if not condition:
        for container in containers:
            value = container.get("hypothesis")
            if isinstance(value, str) and value.strip():
                condition = value.strip()
                break

    detail = str(
        _extract_reflector_solution(artifact_data)
        or _extract_meaningful_insight(artifact_data)
        or ""
    ).strip()
    raw_evidence = artifact_data.get("evidence") or [cycle_id]
    if isinstance(raw_evidence, str):
        raw_evidence = [raw_evidence]
    evidence = [str(item) for item in raw_evidence if isinstance(item, (str, int, float)) and str(item).strip()]
    return condition, detail, evidence[:8] or ([cycle_id] if cycle_id else [])


def _extract_reflector_solution(artifact_data: dict | None) -> str | None:
    """Return concrete reflector advice, preferring it over generic insight text."""
    if not isinstance(artifact_data, dict):
        return None
    containers: list[dict] = [artifact_data]
    for key in ("lesson", "structured_lesson", "reflector_finding", "reflector"):
        value = artifact_data.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ("reflector_recommendation", "recommendation", "recommendation_detail", "detail"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:500]
    return None


def _has_delta_evidence(
    artifact_data: dict | None,
    *,
    repo_root: Path | None = None,
    backlog_title: str = "",
) -> bool:
    if not isinstance(artifact_data, dict):
        return False
    containers = [artifact_data]
    for key in ("lesson", "structured_lesson"):
        if isinstance(artifact_data.get(key), dict):
            containers.append(artifact_data[key])
    if any(
        value.get("delta_evidence") or value.get("reflector_delta")
        or value.get("curator_delta") or value.get("repeat_failure")
        for value in containers
    ):
        return True
    if not repo_root or not backlog_title:
        return False
    wanted = _normalize_lesson_problem(backlog_title)
    return bool(wanted and any(
        isinstance(entry, dict)
        and _normalize_lesson_problem(
            entry.get("demand") or entry.get("task_id") or entry.get("backlog_title") or entry.get("title") or ""
        ) == wanted
        for entry in _bounded_lesson_load(Path(repo_root) / "lessons" / "errors.yaml")
    ))


def _error_condition_title(
    *,
    reason: str,
    violated_check: str = "",
    backlog_title: str = "",
) -> str:
    """Build a matchable condition title for a structured error card.

    Rollback reasons are machine-readable categories, not useful primary
    selection keys. Prefer the concrete check detail, then the task title, and
    finally a stable human-readable condition for reason-only failures.
    """
    check = str(violated_check or "").strip()
    task = str(backlog_title or "").strip()
    reason_labels = {
        "executor_llm_error": "Executor LLM call failed before cycle execution",
        "mutation_surface_violation": "Mutation-surface policy rejected a change outside the allowed files",
        "test_weakening": "Test-weakening guard rejected a change that weakened coverage",
        "gate_failed": "Verification gate rejected the proposed change",
        "blocked_file_present": "Blocked-file policy prevented cycle integration",
        "fitness_sidecar_tamper": "Fitness input changed during executor spawn",
        "out_of_band_main_detected": "Out-of-band origin/main movement prevented integration",
        "system_prompt_overflow": "System prompt exceeded the executor context budget",
        "internal_error": "Bridge internal error stopped cycle processing",
        "switch_base_gate_error": "Switch-base gate could not classify the candidate tree",
        "switch_base_gate_blocked": "Switch-base gate rejected the candidate tree",
    }
    normalized_reason = str(reason or "gate_error").strip()
    human_reason = reason_labels.get(
        normalized_reason,
        f"{normalized_reason.replace('_', ' ').capitalize()} prevented cycle integration",
    )
    if ":" in check:
        detail = check.split(":", 1)[1].strip()
        if detail:
            return f"{human_reason}: {detail}"[:200]
    if task:
        return f"{human_reason} while attempting: {task}"[:200]
    return human_reason[:200]


def _write_structured_error(
    repo_root: Path,
    cycle_id: str,
    reason: str,
    violated_check: str = "",
    budget_used: dict | None = None,
    backlog_title: str = "",
    retry_key: 'str | None' = None,
) -> dict:
    """Record a failed cycle / gate rejection into lessons/errors.yaml and rotate (#1041).

    Mirrors the structured lesson candidate path, storing errors with cycle_id, reason, and violated check.
    Fail-open: failures never raise out of the cycle outcome flow.

    Returns ``{"status": ..., "error_id": ..., "error": ...}``. ``status`` is
    one of:

    - ``"created"`` — the entry was written to ``lessons/errors.yaml`` this call.
    - ``"already_recorded"`` (#1710) — the deterministic ``error_id`` for this
      cycle/date already exists (an executor retry re-running the same
      ``cycle_id`` after an earlier attempt's card was committed and pushed).
      No write is attempted; this is not a failure.
    - ``"write_failed"`` — a write was attempted and raised; ``error`` names
      the exception class and the target path.
    """
    import datetime as _dt
    import json

    from nanobot.runtime.lessons_rotation import rotate_lessons_file

    lessons_dir = repo_root / 'lessons'
    lessons_dir.mkdir(exist_ok=True)
    errors_path = lessons_dir / 'errors.yaml'

    try:
        rotate_lessons_file(errors_path)
    except Exception:
        pass

    wrapper_key: str | None = None
    existing_list: list[dict] = []

    if errors_path.exists():
        try:
            raw_text = errors_path.read_text(encoding='utf-8')
            parsed = None
            try:
                import yaml as _yaml  # type: ignore[import-untyped]
                parsed = _yaml.safe_load(raw_text)
            except ImportError:
                stripped = raw_text.strip()
                if stripped.startswith('{') or stripped.startswith('['):
                    parsed = json.loads(raw_text)

            if isinstance(parsed, list):
                existing_list = [e for e in parsed if isinstance(e, dict)]
                wrapper_key = None
            elif isinstance(parsed, dict):
                if isinstance(parsed.get('errors'), list):
                    existing_list = [e for e in parsed['errors'] if isinstance(e, dict)]
                    wrapper_key = 'errors'
                elif isinstance(parsed.get('lessons'), list):
                    existing_list = [e for e in parsed['lessons'] if isinstance(e, dict)]
                    wrapper_key = 'lessons'
                else:
                    existing_list = []
                    wrapper_key = None
            else:
                existing_list = []
                wrapper_key = None
        except Exception:
            existing_list = []
            wrapper_key = None

    date_str = _dt.date.today().isoformat()
    # ADR-035 rule 1 (#1942): cycle_id is a fresh uuid every cycle now, so
    # the dedup id keys on retry_key (bridge._retry_key_for) instead --
    # cycle_id alone can never repeat across an executor-LLM-error retry
    # any more. Falls back to cycle_id when no retry_key is given (older
    # call sites, e.g. gate rejections outside the executor retry path).
    short_cycle = (retry_key or cycle_id or '')[-12:].replace('cycle-', '')
    error_id = f'ERR-{date_str.replace("-", "")}-{short_cycle[:8]}'

    if any(e.get('id') == error_id for e in existing_list):
        # #1710: an executor retry re-running the same retry_key finds the
        # prior attempt's card already committed and pushed to origin/main
        # (this isolated checkout is fresh off that ref) -- this is not a
        # failed write, it is proof the retry ran and found the card.
        return {"status": "already_recorded", "error_id": error_id, "error": None}

    b_used = budget_used or {}
    tool_calls = int(b_used.get('tool_calls', 0))
    elapsed = int(b_used.get('elapsed_seconds', 0))

    check_str = violated_check or reason or "gate_check"
    condition_title = _error_condition_title(
        reason=reason,
        violated_check=violated_check,
        backlog_title=backlog_title,
    )
    error_entry: dict = {
        'id': error_id,
        'date': date_str,
        'cycle_id': cycle_id,
        'task_id': backlog_title[:80] if backlog_title else 'unknown',
        'title': condition_title,
        'category': reason or 'unknown',
        'hypothesis': f'Cycle failed due to {reason or "gate error"}.',
        'result': f'Failed/rejected: {check_str}',
        'reason': reason or 'unknown',
        'violated_check': check_str,
        'tool_calls': tool_calls,
        'elapsed_seconds': elapsed,
        'generalized_insight': f'Avoid {reason or check_str}: cycle gate verification or execution failed.',
    }

    existing_list.insert(0, error_entry)

    to_write = {wrapper_key: existing_list} if wrapper_key is not None else existing_list

    try:
        try:
            import yaml as _yaml  # type: ignore[import-untyped]
            errors_path.write_text(_yaml.dump(to_write, allow_unicode=True, sort_keys=False), encoding='utf-8')
        except ImportError:
            errors_path.write_text(json.dumps(to_write, indent=2, ensure_ascii=False), encoding='utf-8')
        return {"status": "created", "error_id": error_id, "error": None}
    except Exception as _write_exc:
        # #1710: name the exception class and path so write_failed is
        # diagnosable instead of a bare status with nothing to chase.
        return {
            "status": "write_failed",
            "error_id": error_id,
            "error": f'{type(_write_exc).__name__}:{errors_path}'[:200],
        }


# #1219: ``_auto_seed_backlog_from_research`` (and its only caller-side
# helper ``_active_backlog_is_empty``) (seed two MEMORY.md priorities
# from ``state/research/feed.json`` when the Active backlog is empty) was
# removed. Its input had no writer since ``cycle_planning`` was deleted (#924)
# and froze on 2026-08-22 with two entries; it fired twice in the repository's
# history (2760a525 2026-06-24, 1520d8e7 2026-06-22) and never in the 70 days
# since. The demand lanes, not the research feed, drive the loop now.


def _move_priority_to_completed(
    text: str,
    title_escaped: str,
    backlog_title: str,
    what_was_done: str,
) -> str:
    """Move a [Done] priority block from Active backlog to ## Completed section.

    Finds the priority block in Active backlog, extracts it, removes it from
    Active backlog, and appends a compact entry to ## Completed.
    Returns updated text (unchanged if block not found or no Completed section).
    """
    import re as _re

    # Find the priority block to move (between ### Priority N: ... and next ### or end-of-section)
    block_match = _re.search(
        rf'(###\s+Priority\s+(\d+):\s+{title_escaped}[^\n]*(?:\n(?!###)[^\n]*)*)',
        text,
        _re.MULTILINE,
    )
    if not block_match:
        return text

    priority_num = block_match.group(2)
    full_block = block_match.group(1)

    # Remove the block from Active backlog
    text_without_block = text[:block_match.start()] + text[block_match.end():]
    # Clean up double blank lines left behind
    text_without_block = _re.sub(r'\n{3,}', '\n\n', text_without_block)

    # Build compact completed entry
    short_done = what_was_done[:200].strip() if what_was_done else 'Completed.'
    compact_entry = f'\n### Priority {priority_num}: {backlog_title.strip()} [Done]\n{short_done}\n'

    # Append to ## Completed section
    if '## Completed' in text_without_block:
        # Insert after the ## Completed header line
        text_updated = _re.sub(
            r'(## Completed\n(?:<!-- [^\n]* -->\n)?)',
            rf'\1{compact_entry}',
            text_without_block,
            count=1,
        )
    else:
        # No Completed section — just append at end
        text_updated = text_without_block.rstrip() + f'\n\n## Completed\n{compact_entry}'

    return text_updated


def _is_proposer_request(req: dict[str, Any]) -> bool:
    """Return whether this request came from the LLM proposer, not the operator backlog."""
    source = str(req.get("source_artifact") or "").replace("\\", "/")
    return source == "llm_proposer" or Path(source).name.startswith("llm-proposed-")


def _try_mark_backlog_done(
    *,
    repo_root: Path,
    backlog_title: str,
    what_was_done: str,
    state_dir: Path | None = None,
    cycle_id: str = "",
) -> bool:
    """Safety-net: if subagent forgot to mark its task [Done] in MEMORY.md, do it now.

    Moves the completed priority block from Active backlog to ## Completed section.
    Returns True if MEMORY.md was updated and committed.
    """
    import re as _re
    import subprocess as _sp

    memory_path = repo_root / 'memory' / 'MEMORY.md'
    if not memory_path.exists() or not backlog_title:
        return False
    try:
        text = memory_path.read_text(encoding='utf-8')
    except Exception:
        return False

    title_escaped = _re.escape(backlog_title.strip())

    # Check if already in Completed section
    completed_section_match = _re.search(r'## Completed(.*)', text, _re.DOTALL)
    if completed_section_match:
        completed_text = completed_section_match.group(1)
        if _re.search(rf'{title_escaped}.*\[Done\]', completed_text, _re.IGNORECASE):
            return False  # already moved to Completed

    # Check if marked [Done] inline in Active backlog (old-style — move it)
    in_active_done = _re.search(
        rf'###\s+Priority\s+\d+:\s+{title_escaped}.*\[Done\]', text, _re.IGNORECASE
    )
    # Check if title exists at all in Active backlog (not yet Done)
    in_active = _re.search(rf'###\s+Priority\s+\d+:\s+{title_escaped}', text, _re.IGNORECASE)

    if not in_active:
        if state_dir is not None:
            _record_backlog_done_miss(state_dir, backlog_title, cycle_id, "active_title_not_found")
        return False  # title not found anywhere active

    # If not yet marked Done, mark it first
    if not in_active_done:
        text = _re.sub(
            rf'(###\s+Priority\s+\d+:\s+{title_escaped})',
            r'\1 [Done]',
            text,
            count=1,
        )

    # Move block to ## Completed section
    updated = _move_priority_to_completed(
        text=text,
        title_escaped=title_escaped,
        backlog_title=backlog_title,
        what_was_done=what_was_done,
    )
    if updated == text:
        if state_dir is not None:
            _record_backlog_done_miss(state_dir, backlog_title, cycle_id, "completion_block_not_updated")
        return False

    try:
        memory_path.write_text(updated, encoding='utf-8')
    except Exception:
        return False

    _repo = str(repo_root)
    _git = ['git', '-c', f'safe.directory={_repo}', '-C', _repo]
    _sp.run(_git + ['add', 'memory/MEMORY.md'], capture_output=True)
    result = _sp.run(
        _git + ['commit', '-m', f'chore: move "{backlog_title[:60]}" to Completed (bridge safety-net)'],
        capture_output=True, text=True,
    )
    committed = result.returncode == 0
    if state_dir is not None:
        _record_backlog_done_event(
            state_dir, backlog_title, cycle_id,
            "hit_updated" if committed else "hit_update_uncommitted",
        )
    # #1219: the auto-seed of MEMORY.md priorities from state/research/feed.json
    # that used to follow here is gone with its writer-less input (see
    # _move_priority_to_completed's neighbour comment above).
    return committed


def _record_backlog_done_event(
    state_dir: Path, backlog_title: str, cycle_id: str, outcome: str,
) -> None:
    """Journal a completion-key hit or miss for post-hoc key-drift diagnosis."""
    try:
        from nanobot.runtime.cycle_ledger import append_event
        append_event(state_dir, {
            "phase": "backlog_done_guard",
            "outcome": outcome,
            "backlog_title": str(backlog_title or "")[:200],
            "cycle_id": str(cycle_id or ""),
        })
    except Exception:
        pass


def _record_backlog_done_miss(
    state_dir: Path, backlog_title: str, cycle_id: str, reason: str,
) -> None:
    _record_backlog_done_event(state_dir, backlog_title, cycle_id, "miss:" + reason)


def _write_bridge_completed_result(
    *,
    state_dir: Path,
    req: dict,
    request_id: str,
    cycle_id: str,
    goal_id: str,
    files_changed: list[str],
    commits_pushed: int,
    result_status: str = 'completed',
    key_learnings: list[str] | None = None,
    revisions: dict | None = None,
    backlog_title: str = '',
    rollback: dict | None = None,
    extra_learnings: list[str] | None = None,
    delivered: bool | None = None,
) -> None:
    """Write a real subagent-result-v1 artifact after bridge LLM execution.

    Overwrites any blocked stub left by the coordinator materializer so that
    the coordinator's _ambition_underutilization_reasons() sees a completed
    result instead of always flagging subagents_unused=true.

    Args:
        result_status: 'completed', 'already_done', 'no_commit', or 'blocked'
            (R12: smoke-gate revision cap reached without passing). The exact
            cycle-success-tag replay path keeps the historical terminal status
            for result-schema compatibility; its ledger reason is the distinct
            ``already_done_tag``.
        key_learnings: override default learnings list.
        extra_learnings: appended AFTER the (default or overridden) learnings
            — used for the #789 spawn-window integrity warning.
        revisions: smoke-gate repair-loop record from stop_guards.revision_outcome.
        rollback: cycle-branch integration record (R8-R15) —
            ``{"integrated": bool, "cycle_branch": str, "main_sha_before": str,
            "main_sha_after": str, "reason": str | None, "auto_committed": bool}``.
            ``main_sha_before`` and ``main_sha_after`` are equal whenever
            ``integrated`` is False — a git-verifiable guarantee that a
            non-integrated cycle never moved ``origin/main``. ``auto_committed``
            is True when the bridge itself committed uncommitted subagent work
            before the gate (#666); see :func:`_auto_commit_uncommitted_work`.
    """
    import datetime as _dt
    results_dir = state_dir / 'subagents' / 'results'
    results_dir.mkdir(parents=True, exist_ok=True)

    safe_id = request_id.replace('/', '_')[:120]
    result_path = results_dir / f'result-{safe_id}.json'

    if result_status == 'already_done':
        summary = 'Cycle already carries a success tag — exact replay guard; skipped re-execution.'
    elif commits_pushed:
        summary = (
            f'Bridge subagent committed {commits_pushed} change(s): '
            f'{", ".join(files_changed[:3]) if files_changed else "(unknown)"}'
        )
    else:
        summary = 'Bridge subagent ran but produced no new commits.'

    if key_learnings is None:
        if commits_pushed > 0:
            _files_str = ', '.join(files_changed[:3]) if files_changed else '(unknown)'
            # #1727: dropped the trailing "Reward signal will be upgraded by
            # coordinator" sentence — no reader ever consumed it; it just
            # rode along into every '## Previous attempts' line.
            key_learnings = [f'Committed {commits_pushed} change(s) to: {_files_str}.']
        elif result_status == 'already_done':
            key_learnings = [
                'Cycle already carries a success tag (exact replay guard). '
                'No subagent spawn needed.',
            ]
        else:
            key_learnings = [
                'Subagent completed without new commits. '
                'Possible causes: (1) task already done, (2) instructions unclear, '
                '(3) subagent explored but did not implement. '
                'Next cycle: check if task is already done before spawning.',
            ]
    if extra_learnings:
        key_learnings = list(key_learnings) + list(extra_learnings)

    payload = {
        'schema_version': 'subagent-result-v1',
        'request_id': request_id,
        'request_path': str(state_dir / 'subagents' / 'requests' / f'request-{cycle_id}.json'),
        'cycle_id': cycle_id,
        'goal_id': goal_id,
        'task_id': req.get('task_id') or req.get('semantic_task_id') or 'subagent-verify-materialized-improvement',
        'semantic_task_id': req.get('semantic_task_id') or req.get('task_id') or 'subagent-verify-materialized-improvement',
        'verification_task_id': request_id,
        'result_status': result_status,
        'status': result_status,
        'materialized_from': 'bridge_llm_execution',
        'executor': 'bridge',
        'created_at': _dt.datetime.now(_dt.timezone.utc).isoformat(),
        'files_changed': files_changed,
        'commits_pushed': commits_pushed,
        'delivered': bool(delivered) if delivered is not None else None,
        'summary': summary,
        'key_learnings': key_learnings,
        'learning_classification': (
            'completed_with_evidence' if files_changed
            else 'already_done_tag' if result_status == 'already_done'
            else 'completed_no_commit'
        ),
        'profile': req.get('profile') or 'bounded_execution',
        'source_artifact': req.get('source_artifact') or '',
        'revisions': revisions,
        'backlog_title': backlog_title,
        # #798: the request's own target path (None when it carries no
        # ``Target path:`` marker) — lets _recent_failure_match compare a new
        # proposal's target against this entry's instead of matching on
        # shared verb vocabulary across different artifacts.
        # _extract_target_path is fail-open by construction.
        'target_path': _extract_target_path(req),
        'rollback': rollback,
        # #1280/#1765 (ADR-035 rule 1, #1942): the stable cross-cycle key
        # _recent_failure_match's executor_llm_error exemption reads,
        # since request_id no longer survives across cycles.
        'retry_key': req.get('retry_key') or '',
    }

    try:
        from nanobot.runtime._io import write_json_atomic

        write_json_atomic(result_path, payload)
        print(f'bridge-result: wrote {result_status} result to {result_path.name}')
    except Exception as exc:
        print(f'bridge-result: failed to write result: {exc}')


def _ensure_line_buffered_streams() -> None:
    """Force line-buffered stdout/stderr so journald timestamps reflect real event time.

    Under systemd, this process's stdout/stderr are a pipe to the journal, which
    Python (and libc) will fully-buffer by default. That delays flush of
    ``print()`` output — sometimes by minutes — so journal timestamps drift from
    the actual event, which previously misled an incident investigation (see
    docs/specs/subagent-bridge/spec.md). ``reconfigure`` is Python 3.7+; guard
    against streams that don't support it (e.g. when stdout/stderr are replaced
    by a non-reconfigurable object in tests).
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):
            pass


def cli_main() -> int:
    """Synchronous entry point used by the ``scripts/`` wrapper and console script."""
    _ensure_line_buffered_streams()
    return asyncio.run(main())


def _parse_explore_mode(req: dict) -> tuple[int, str]:
    task = req.get('task') or req.get('task_title') or ""
    try:
        import re
        m = re.search(r'(?i)^\s*explore:\s*(\d+)', task, flags=re.MULTILINE)
        if m:
            n = int(m.group(1))
            n = max(1, min(n, 3))

            meas_m = re.search(r'(?i)^\s*measurement:\s*([a-zA-Z0-9_\-]+)', task, flags=re.MULTILINE)
            metric = meas_m.group(1) if meas_m else ""
            return n, metric
        return 1, ""
    except Exception:
        return 1, ""


# NOTE: keep this guard the LAST statement in the module. Under
# ``python -m nanobot.runtime.bridge`` the module body executes top-to-bottom
# with ``__name__ == '__main__'``, so any def placed below this block does not
# exist yet when cli_main() starts the loop — the live bridge then dies with a
# NameError that module-importing tests can never catch (incident 2026-09-01:
# _parse_explore_mode defined below this guard killed every cycle for 8 hours).
if __name__ == '__main__':
    _exit_code = cli_main()
    # #1197: every ordinary exit of a live bridge run is recorded durably
    # (uncaught exceptions are recorded by the sys.excepthook armed in
    # nanobot/__init__). A disabled bridge still never touches STATE_DIR.
    if BRIDGE_ENABLED:
        # #1765: a supplier outage exits non-zero (systemd still sees a
        # non-clean run) but is deliberately NEVER handed to record_exit —
        # its outcome is a strict success|failure binary with no third
        # state, and forcing either box would move exit_streak's
        # consecutive_failures for a supplier's uptime, not the loop's own
        # defect (see EXIT_SUPPLIER_PAUSED's own comment).
        _skip_exit_record = _exit_code == EXIT_SUPPLIER_PAUSED
        if not _skip_exit_record:
            try:
                from nanobot import crash_record as _crash_record

                _crash_record.record_exit(
                    STATE_DIR,
                    outcome="success" if _exit_code == 0 else "failure",
                    exit_status=_exit_code,
                )
            except Exception as _record_exc:  # already printed by the recorder; keep the run's own code
                print(f"bridge: exit record not written: {_record_exc!r}", file=sys.stderr)
    raise SystemExit(_exit_code)
