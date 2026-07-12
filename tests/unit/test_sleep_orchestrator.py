"""Unit tests for ``remory.sleep.orchestrator``."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from remory import paths
from remory.backends.base import HeadlessMeta, HeadlessResult
from remory.locking import LockBusyError, topic_lock
from remory.raw import RawFrontmatter, RawSource, RawStatus, list_raw, read_raw, write_raw
from remory.schema import load_builtin
from remory.sleep import (
    SectionOutcome,
    SleepError,
    SleepResult,
    SleepStatus,
    sleep,
)
from remory.sleep import extract as extract_mod
from remory.sleep.critique import write_review
from remory.sleep.extract import ExtractCandidate
from remory.sleep.extract import extract as extract_fn
from remory.sleep.merge import merge_section
from remory.state import (
    StateDoc,
    StateFrontmatter,
    StateSection,
    is_canonical,
    read_state,
    write_state,
)
from remory.topic import load_topic, read_meta
from tests.conftest import SeededTopic
from tests.fakes.fake_backend import FakeBackend

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock only")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _result(text: str) -> HeadlessResult:
    return HeadlessResult(
        text=text,
        session_id="s",
        duration_ms=1,
        num_turns=1,
        stop_reason="end_turn",
        meta=HeadlessMeta(raw_envelope=None),
    )


def _job_profile_extract_payload(seeded: SeededTopic) -> str:
    """Build an extract payload that targets all candidate-receiving sections.

    Uses the first pending raw as evidence for ``skills_and_strengths`` and
    ``hard_constraints`` (LLM-merged), and the second pending raw for
    ``evidence_log`` (append-only).
    """
    paths_list: list[Path] = list(seeded.pending_paths)
    assert paths_list, "_job_profile_extract_payload requires at least 1 pending"
    p0 = paths_list[0]
    p1 = paths_list[1] if len(paths_list) > 1 else paths_list[0]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    rel1 = f"raw/{p1.parent.name}/{p1.name}"
    return json.dumps(
        {
            "skills_and_strengths": [{"text": "solo deep-focus work", "evidence": rel0}],
            "hard_constraints": [{"text": "no relocation 2y", "evidence": rel0}],
            "evidence_log": [{"text": "Logged insight", "evidence": rel1}],
        }
    )


def _all_responses_for_full_pipeline(seeded: SeededTopic) -> list[HeadlessResult]:
    """Canned responses for a job-profile (merge_and_critique) sleep run.

    Order: extract, merge(skills) draft, merge(skills) revise, merge(hard) draft,
    merge(hard) revise, critique. evidence_log is append-only -- no LLM call.
    """
    return [
        _result(_job_profile_extract_payload(seeded)),
        _result("(skills) drafted body\n"),
        _result("(skills) revised body\n"),
        _result("(constraints) drafted body\n"),
        _result("(constraints) revised body\n"),
        _result("# Review\n\nLooks consistent.\n"),
    ]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_sleep_no_pending_returns_no_pending_no_backup_no_meta_change(
    seeded_topic_factory: Callable[..., SeededTopic],
) -> None:
    seeded = seeded_topic_factory(pending_count=0)
    backend = FakeBackend(headless_results=[])
    meta_before = read_meta(seeded.topic_dir)

    result = sleep(topic_dir=seeded.topic_dir, backend=backend)

    assert isinstance(result, SleepResult)
    assert result.status is SleepStatus.NO_PENDING
    assert result.backup_path is None
    assert result.consolidated_count == 0
    # Backend was not invoked.
    assert backend.headless_calls == []
    # Meta unchanged.
    assert read_meta(seeded.topic_dir) == meta_before
    # No backup produced.
    assert not paths.backups_dir(seeded.topic_dir).exists() or not list(
        paths.backups_dir(seeded.topic_dir).glob("*.bak")
    )


def test_sleep_takes_backup_before_attempting_merge(
    seeded_topic: SeededTopic,
) -> None:
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    assert result.backup_path is not None
    assert result.backup_path.exists()
    backups = list(paths.backups_dir(seeded_topic.topic_dir).glob("*.bak"))
    assert len(backups) == 1


def test_sleep_backup_uses_atomic_write_bytes_not_shutil_copy(
    seeded_topic: SeededTopic,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pinned by C5: backup goes through ``atomic_write_bytes``, not ``shutil.copy``."""
    calls: list[tuple[Path, bytes]] = []

    from remory.sleep import orchestrator as orch

    real = orch.atomic_write_bytes

    def spy(path: Path, data: bytes) -> None:
        calls.append((path, data))
        real(path, data)

    monkeypatch.setattr(orch, "atomic_write_bytes", spy)

    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    assert len(calls) == 1
    backup_path, _ = calls[0]
    assert backup_path.name.endswith(".bak")
    assert ".backups" in backup_path.parts


def test_sleep_acquires_topic_lock_for_full_pipeline(
    seeded_topic: SeededTopic,
    multi_process_lock_holder: Callable[[Path], object],
) -> None:
    """If another process holds the lock, sleep with default lock_timeout=0 raises."""
    multi_process_lock_holder(seeded_topic.topic_dir)
    backend = FakeBackend(headless_results=[])
    with pytest.raises(LockBusyError):
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    # Backend was never invoked because we never got past the lock.
    assert backend.headless_calls == []


def test_sleep_skips_llm_for_append_only_sections(
    seeded_topic: SeededTopic,
) -> None:
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    # 6 calls total: extract + 2*(merge+revise) + critique. Append-only is mechanical.
    assert len(backend.headless_calls) == 6
    agents = [call["agent"] for call in backend.headless_calls]
    # No "merger" call has an evidence_log section in its prompt (we already
    # tested isolation in prompts; here we assert the section was not given
    # to the merger at all).
    for call, agent in zip(backend.headless_calls, agents, strict=True):
        if agent == "merger":
            prompt = call["prompt"]
            assert isinstance(prompt, str)
            assert "Evidence log" not in prompt


def test_sleep_skips_merge_call_for_section_with_no_candidates(
    seeded_topic: SeededTopic,
) -> None:
    """If extract returns candidates only for a subset of sections, only those merge."""
    p0 = seeded_topic.pending_paths[0]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    payload = json.dumps(
        {
            "skills_and_strengths": [{"text": "x", "evidence": rel0}],
        }
    )
    # extract + 2 merge calls (draft + revise) for skills_and_strengths only +
    # critique. No call for any other section.
    backend = FakeBackend(
        headless_results=[
            _result(payload),
            _result("draft\n"),
            _result("revised\n"),
            _result("# Review\n\nok\n"),
        ]
    )
    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    assert len(backend.headless_calls) == 4
    actions = {o.section_id: o.action for o in result.section_outcomes}
    assert actions["skills_and_strengths"] == "llm_merge"
    assert actions["hard_constraints"] == "skipped_no_candidates"
    assert actions["evidence_log"] == "skipped_no_candidates"


def test_sleep_single_pass_does_not_write_review_md(
    seeded_topic_factory: Callable[..., SeededTopic],
) -> None:
    """Workout schema is single_pass; no critique, no _review.md."""
    seeded = seeded_topic_factory(schema_name="workout", pending_count=1)
    p0 = seeded.pending_paths[0]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    payload = json.dumps(
        {
            "current_plan": [{"text": "more squats", "evidence": rel0}],
        }
    )
    backend = FakeBackend(
        headless_results=[
            _result(payload),
            _result("merged plan\n"),
        ]
    )
    result = sleep(topic_dir=seeded.topic_dir, backend=backend)
    assert result.review_path is None
    assert not paths.review_file(seeded.topic_dir).exists()
    # Only 2 calls: extract + 1 merge (no revise on single_pass).
    assert len(backend.headless_calls) == 2


def test_sleep_merge_and_critique_writes_review_md(
    seeded_topic: SeededTopic,
) -> None:
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    assert result.review_path is not None
    assert result.review_path.exists()
    assert "Looks consistent." in result.review_path.read_text(encoding="utf-8")


def test_sleep_invokes_progress_callback_with_per_stage_status_strings(
    seeded_topic: SeededTopic,
) -> None:
    """Progress callback fires once per stage boundary so the CLI can
    surface activity during a long-running sleep. Without this the user
    sits in front of a silent terminal for 1-2 minutes wondering whether
    anything is happening."""
    captured: list[str] = []
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    sleep(
        topic_dir=seeded_topic.topic_dir,
        backend=backend,
        progress=captured.append,
    )

    joined = "\n".join(captured)
    # Extract fires first with the pending count.
    assert any("Extracting" in line and "2" in line for line in captured), joined
    # Each LLM-merged section gets a "Merging section: <id>..." line.
    assert any("Merging section: skills_and_strengths" in line for line in captured), joined
    assert any("Merging section: hard_constraints" in line for line in captured), joined
    # append_only sections get an "Appending ... to section: <id>..." line
    # when they have candidates (evidence_log here).
    assert any("Appending" in line and "evidence_log" in line for line in captured), joined
    # Critique fires last.
    assert any("Critiquing" in line for line in captured), joined


def test_sleep_does_not_call_progress_callback_when_none(
    seeded_topic: SeededTopic,
) -> None:
    """Default callback is None; orchestrator must not crash trying to
    invoke it. Tests run with progress=None as the common path."""
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    # Smoke: this would raise if the orchestrator forgot to guard the
    # None callback.
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend, progress=None)


def test_sleep_critique_failure_returns_success_with_warnings_no_review_md_state_md_still_written(
    seeded_topic: SeededTopic,
) -> None:
    """D2: critique failure is non-fatal; state.md still written; status warns."""
    extract = _result(_job_profile_extract_payload(seeded_topic))
    backend = FakeBackend(
        headless_results=[
            extract,
            _result("(skills) draft\n"),
            _result("(skills) revised\n"),
            _result("(constraints) draft\n"),
            _result("(constraints) revised\n"),
            _result("   \n"),  # critique returns whitespace -> CritiqueError
        ]
    )
    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    assert result.status is SleepStatus.SUCCESS_WITH_WARNINGS
    assert result.review_path is None
    assert not paths.review_file(seeded_topic.topic_dir).exists()
    # state.md was still written.
    state = read_state(paths.state_file(seeded_topic.topic_dir))
    assert state.frontmatter.entries_consolidated == 2
    # A note carries the failure message.
    assert any("critique failed" in n for n in result.notes)


def test_sleep_extract_failure_raises_sleep_error_no_backup_raw_entries_still_pending(
    seeded_topic: SeededTopic,
) -> None:
    """D5: extract failure aborts before backup; raws untouched."""
    backend = FakeBackend(
        headless_results=[
            _result("malformed garbage 1"),
            _result("malformed garbage 2"),
        ]
    )
    with pytest.raises(SleepError) as excinfo:
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    err = excinfo.value
    assert err.stage == "extract"
    assert err.backup_path is None
    # No backup written.
    assert not paths.backups_dir(seeded_topic.topic_dir).exists() or not list(
        paths.backups_dir(seeded_topic.topic_dir).glob("*.bak")
    )
    # Raw entries still pending.
    pending_after = list_raw(seeded_topic.topic_dir, status=RawStatus.PENDING)
    assert len(pending_after) == 2


def test_sleep_merge_failure_raises_sleep_error_with_backup_path_state_path_stage_cause(
    seeded_topic: SeededTopic,
) -> None:
    from remory.backends.base import BackendInvocationError

    backend = FakeBackend(
        headless_results=[
            _result(_job_profile_extract_payload(seeded_topic)),
            BackendInvocationError("boom 1", exit_code=1),
            BackendInvocationError("boom 2", exit_code=1),
            BackendInvocationError("boom 3", exit_code=1),
        ]
    )
    with pytest.raises(SleepError) as excinfo:
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    err = excinfo.value
    assert err.stage == "merge"
    assert err.backup_path is not None
    assert err.backup_path.exists()
    assert err.state_path == paths.state_file(seeded_topic.topic_dir)
    assert err.cause is not None


def test_sleep_merge_failure_leaves_state_md_unchanged_raws_still_pending_meta_unchanged(
    seeded_topic: SeededTopic,
) -> None:
    from remory.backends.base import BackendInvocationError

    state_path = paths.state_file(seeded_topic.topic_dir)
    state_before = state_path.read_bytes()
    meta_before = read_meta(seeded_topic.topic_dir)

    backend = FakeBackend(
        headless_results=[
            _result(_job_profile_extract_payload(seeded_topic)),
            BackendInvocationError("b", exit_code=1),
            BackendInvocationError("b", exit_code=1),
            BackendInvocationError("b", exit_code=1),
        ]
    )
    with pytest.raises(SleepError):
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    # state.md unchanged.
    assert state_path.read_bytes() == state_before
    # meta.yaml unchanged.
    assert read_meta(seeded_topic.topic_dir) == meta_before
    # raws still pending.
    pending_after = list_raw(seeded_topic.topic_dir, status=RawStatus.PENDING)
    assert len(pending_after) == 2


def test_sleep_degenerate_merge_output_both_attempts_aborts_without_erasing_section(
    seeded_topic: SeededTopic,
) -> None:
    """Core anti-erasure regression: a section whose merge stays degenerate on
    both attempts aborts the sleep cleanly instead of writing an empty body.

    The first LLM-merged section (skills_and_strengths) draft returns empty
    twice (first + stricter retry) -> MergeError -> SleepError(stage="merge").
    state.md must be byte-for-byte unchanged, raws still PENDING, and the
    pre-sleep backup written.
    """
    state_path = paths.state_file(seeded_topic.topic_dir)
    state_before = state_path.read_bytes()

    backend = FakeBackend(
        headless_results=[
            _result(_job_profile_extract_payload(seeded_topic)),
            _result("   \n"),  # skills draft: degenerate (whitespace-only)
            _result("# Skills\n"),  # skills draft stricter retry: degenerate (heading)
        ]
    )
    with pytest.raises(SleepError) as excinfo:
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    err = excinfo.value
    assert err.stage == "merge"
    # (a) state.md byte-for-byte unchanged.
    assert state_path.read_bytes() == state_before
    # (b) pending raws untouched -- mark_status never ran.
    pending_after = list_raw(seeded_topic.topic_dir, status=RawStatus.PENDING)
    assert len(pending_after) == 2
    # (c) a backup .bak was written.
    assert err.backup_path is not None
    assert err.backup_path.exists()
    backups = list(paths.backups_dir(seeded_topic.topic_dir).glob("*.bak"))
    assert len(backups) == 1


def test_sleep_marks_consolidated_only_after_state_md_written(
    seeded_topic: SeededTopic,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If write_state somehow ran but mark_status didn't, raws would be lost.

    We verify the order via spy: write_state must complete before any
    mark_status call observes the new status.
    """
    from remory.sleep import orchestrator as orch

    write_state_calls: list[float] = []
    mark_status_calls: list[float] = []

    real_ws = orch.write_state
    real_ms = orch.mark_status

    import time

    def spy_ws(path: Path, doc: object) -> None:
        write_state_calls.append(time.monotonic())
        real_ws(path, doc)  # type: ignore[arg-type]

    def spy_ms(entries: object, status: object) -> object:
        mark_status_calls.append(time.monotonic())
        return real_ms(entries, status)  # type: ignore[arg-type]

    monkeypatch.setattr(orch, "write_state", spy_ws)
    monkeypatch.setattr(orch, "mark_status", spy_ms)

    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    assert write_state_calls and mark_status_calls
    assert write_state_calls[0] < mark_status_calls[0]


def test_sleep_meta_updates_last_consolidated_and_pending_count_zero(
    seeded_topic: SeededTopic,
) -> None:
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    before = datetime.now(UTC)
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    after = datetime.now(UTC)
    meta = read_meta(seeded_topic.topic_dir)
    assert meta.pending_count == 0
    assert meta.last_consolidated is not None
    assert before <= meta.last_consolidated <= after


def test_sleep_meta_total_entries_unchanged_by_sleep(
    seeded_topic: SeededTopic,
) -> None:
    """D3: total_entries is the count of raw files; sleep does not change it."""
    meta_before = read_meta(seeded_topic.topic_dir)
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    meta_after = read_meta(seeded_topic.topic_dir)
    assert meta_after.total_entries == meta_before.total_entries


def test_sleep_state_frontmatter_entries_consolidated_increments_by_n(
    seeded_topic: SeededTopic,
) -> None:
    """D3: entries_consolidated lives in state.md frontmatter, NOT meta.yaml."""
    state = read_state(paths.state_file(seeded_topic.topic_dir))
    before = state.frontmatter.entries_consolidated
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    after = read_state(paths.state_file(seeded_topic.topic_dir)).frontmatter.entries_consolidated
    assert after == before + len(seeded_topic.pending_paths)


def test_sleep_lock_busy_raises_lock_busy_error_no_writes(
    seeded_topic: SeededTopic,
    multi_process_lock_holder: Callable[[Path], object],
) -> None:
    multi_process_lock_holder(seeded_topic.topic_dir)
    state_before = paths.state_file(seeded_topic.topic_dir).read_bytes()
    meta_before = read_meta(seeded_topic.topic_dir)
    backend = FakeBackend(headless_results=[])
    with pytest.raises(LockBusyError):
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    # No writes.
    assert paths.state_file(seeded_topic.topic_dir).read_bytes() == state_before
    assert read_meta(seeded_topic.topic_dir) == meta_before
    assert not paths.backups_dir(seeded_topic.topic_dir).exists() or not list(
        paths.backups_dir(seeded_topic.topic_dir).glob("*.bak")
    )


def test_sleep_dry_run_writes_nothing_holds_lock_skips_critique(
    seeded_topic: SeededTopic,
) -> None:
    """D8: dry_run holds lock, runs stages 1+2, skips critique, writes nothing."""
    state_before = paths.state_file(seeded_topic.topic_dir).read_bytes()
    meta_before = read_meta(seeded_topic.topic_dir)
    # Only extract + 2 merge sections (draft + revise each = 4) -- NO critique.
    extract = _result(_job_profile_extract_payload(seeded_topic))
    backend = FakeBackend(
        headless_results=[
            extract,
            _result("(skills) draft\n"),
            _result("(skills) revised\n"),
            _result("(constraints) draft\n"),
            _result("(constraints) revised\n"),
        ]
    )
    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend, dry_run=True)
    # Nothing on disk changed.
    assert paths.state_file(seeded_topic.topic_dir).read_bytes() == state_before
    assert read_meta(seeded_topic.topic_dir) == meta_before
    assert not paths.review_file(seeded_topic.topic_dir).exists()
    assert not paths.backups_dir(seeded_topic.topic_dir).exists() or not list(
        paths.backups_dir(seeded_topic.topic_dir).glob("*.bak")
    )
    # Backend was called for stages 1+2 only (no critique call).
    agents = [c["agent"] for c in backend.headless_calls]
    assert "critic" not in agents
    # Result carries the proposed text.
    assert any("DRY-RUN" in n for n in result.notes)
    assert any("proposed_state_md" in n for n in result.notes)


def test_sleep_section_outcomes_match_schema_order(
    seeded_topic: SeededTopic,
) -> None:
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))
    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    schema = load_builtin("job-profile")
    assert [o.section_id for o in result.section_outcomes] == [s.id for s in schema.sections]


def test_sleep_no_state_md_skips_backup_proceeds_with_empty_current_text(
    seeded_topic_factory: Callable[..., SeededTopic],
) -> None:
    """D7 first arm: no state.md -> skip backup, proceed."""
    seeded = seeded_topic_factory(seed_state=False, pending_count=1)
    state_path = paths.state_file(seeded.topic_dir)
    assert not state_path.exists()
    p0 = seeded.pending_paths[0]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    payload = json.dumps({"skills_and_strengths": [{"text": "x", "evidence": rel0}]})
    backend = FakeBackend(
        headless_results=[
            _result(payload),
            _result("draft\n"),
            _result("revised\n"),
            _result("# Review\n\nok\n"),
        ]
    )
    result = sleep(topic_dir=seeded.topic_dir, backend=backend)
    assert result.backup_path is None
    # state.md created fresh.
    assert state_path.exists()


# ---------------------------------------------------------------------------
# Schema-drift detection (bidirectional walk)
# ---------------------------------------------------------------------------


def _seed_state_with_drift_section(
    seeded: SeededTopic,
    *,
    drift_title: str,
    drift_body: str,
) -> None:
    """Overwrite state.md with one that has all schema sections plus an extra.

    The schema-driven sections each get an empty-ish body; the orphan
    section is the one we expect the orchestrator to detect as drift.
    """
    schema = load_builtin(seeded.schema_name)
    sections: list[StateSection] = [StateSection(title=s.title, body="\n") for s in schema.sections]
    sections.append(StateSection(title=drift_title, body=drift_body))
    doc = StateDoc(
        frontmatter=StateFrontmatter(
            schema=seeded.schema_name,
            schema_version=schema.version,
            last_consolidated=None,
            entries_consolidated=0,
        ),
        sections=sections,
    )
    state_path = paths.state_file(seeded.topic_dir)
    with topic_lock(seeded.topic_dir):
        write_state(state_path, doc)


def _seed_state_with_drift_sections(
    seeded: SeededTopic,
    *,
    drift: list[tuple[str, str]],
) -> None:
    """Overwrite state.md with schema sections plus extra drift sections.

    ``drift`` is a list of ``(title, body)`` appended after the schema
    sections, in the given order, so tests can pin the source order the
    orchestrator must preserve.
    """
    schema = load_builtin(seeded.schema_name)
    sections: list[StateSection] = [StateSection(title=s.title, body="\n") for s in schema.sections]
    sections.extend(StateSection(title=title, body=body) for title, body in drift)
    doc = StateDoc(
        frontmatter=StateFrontmatter(
            schema=seeded.schema_name,
            schema_version=schema.version,
            last_consolidated=None,
            entries_consolidated=0,
        ),
        sections=sections,
    )
    state_path = paths.state_file(seeded.topic_dir)
    with topic_lock(seeded.topic_dir):
        write_state(state_path, doc)


def test_sleep_preserves_drift_section_with_warning_log_and_note_and_with_warnings_status(
    seeded_topic: SeededTopic,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Drift section is preserved with a WARNING log + note + WITH_WARNINGS status.

    Pre-seed state.md with sections matching the job-profile schema plus
    one extra "X-orphan" section. After sleep, the rewritten state.md
    must STILL contain the orphan -- carried through verbatim at the end
    of the document -- because the README invites users to edit
    state.md. The preservation is loud, not silent: a WARNING log + a
    note + the WITH_WARNINGS status. The pre-sleep .bak remains an
    additional recovery path.
    """
    drift_title = "X-orphan"
    drift_body = "user-authored content the schema does not know about\n"
    _seed_state_with_drift_section(seeded_topic, drift_title=drift_title, drift_body=drift_body)
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    with caplog.at_level(logging.WARNING, logger="remory.sleep.orchestrator"):
        result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    # Status flips to WITH_WARNINGS purely because of the preserved drift.
    assert result.status is SleepStatus.SUCCESS_WITH_WARNINGS
    # Note is present (literal format pinned) and mentions preservation + title.
    expected_note = (
        f"preserved section '{drift_title}' (not in schema; kept at the end of state.md)"
    )
    assert expected_note in result.notes
    # Exactly one drift WARNING record, with the structured extras we promised.
    drift_records = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and getattr(r, "drift_section_title", None) == drift_title
    ]
    assert len(drift_records) == 1
    rec = drift_records[0]
    assert getattr(rec, "stage", None) == "merge"
    assert getattr(rec, "topic", None) == seeded_topic.topic_dir.name
    assert getattr(rec, "sleep_run_id", None) == result.run_id
    assert getattr(rec, "preserved_content_preview", None) == drift_body[:200]
    # Rewritten state.md STILL carries the orphan, positioned AFTER all
    # schema sections, with its body intact.
    state_after = read_state(paths.state_file(seeded_topic.topic_dir))
    titles = [s.title for s in state_after.sections]
    assert drift_title in titles
    schema = load_builtin("job-profile")
    schema_titles = [s.title for s in schema.sections]
    assert titles == [*schema_titles, drift_title]
    preserved = next(s for s in state_after.sections if s.title == drift_title)
    assert preserved.body.strip() == drift_body.strip()
    # Backup exists at result.backup_path; it is an additional recovery path.
    assert result.backup_path is not None
    assert result.backup_path.exists()


def test_sleep_preserves_multiple_drift_sections_in_source_order_after_schema_sections(
    seeded_topic: SeededTopic,
) -> None:
    """Two drift sections are carried through in source order, after schema sections.

    Pins ordering: schema sections first (schema order), then the drift
    sections in the order they appeared in the original state.md.
    """
    _seed_state_with_drift_sections(
        seeded_topic,
        drift=[("Notes", "first drift body\n"), ("Scratch", "second drift body\n")],
    )
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    assert result.status is SleepStatus.SUCCESS_WITH_WARNINGS
    state_after = read_state(paths.state_file(seeded_topic.topic_dir))
    titles = [s.title for s in state_after.sections]
    schema = load_builtin("job-profile")
    schema_titles = [s.title for s in schema.sections]
    assert titles == [*schema_titles, "Notes", "Scratch"]


def test_sleep_no_drift_does_not_emit_warning_or_note_keeps_success_status(
    seeded_topic: SeededTopic,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When state.md sections all match the schema, drift detection is silent.

    Default seeded state.md has exactly the schema's sections; there is
    no drift to surface. Status stays SUCCESS, no drift note appears,
    and no WARNING records about drift are emitted.
    """
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    with caplog.at_level(logging.WARNING, logger="remory.sleep.orchestrator"):
        result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    assert result.status is SleepStatus.SUCCESS
    assert not any("preserved section" in n for n in result.notes)
    drift_records = [
        r for r in caplog.records if getattr(r, "drift_section_title", None) is not None
    ]
    assert drift_records == []


def test_sleep_drift_preserve_preview_truncates_to_200_chars(
    seeded_topic: SeededTopic,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The WARNING record's content preview is exactly the first 200 chars.

    No truncation marker, no whitespace tweaks. The user reading the
    log can copy the preview verbatim and grep for context.
    """
    drift_title = "X-orphan"
    drift_body = ("a" * 500) + "\n"
    _seed_state_with_drift_section(seeded_topic, drift_title=drift_title, drift_body=drift_body)
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    with caplog.at_level(logging.WARNING, logger="remory.sleep.orchestrator"):
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    drift_records = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and getattr(r, "drift_section_title", None) == drift_title
    ]
    assert len(drift_records) == 1
    preview = getattr(drift_records[0], "preserved_content_preview", None)
    assert isinstance(preview, str)
    assert preview == "a" * 200


def test_sleep_dry_run_proposed_state_md_includes_drift_section(
    seeded_topic: SeededTopic,
) -> None:
    """Dry-run proposed state.md (in notes) includes the preserved drift section."""
    drift_title = "X-orphan"
    drift_body = "user-authored content the schema does not know about\n"
    _seed_state_with_drift_section(seeded_topic, drift_title=drift_title, drift_body=drift_body)
    extract = _result(_job_profile_extract_payload(seeded_topic))
    backend = FakeBackend(
        headless_results=[
            extract,
            _result("(skills) draft\n"),
            _result("(skills) revised\n"),
            _result("(constraints) draft\n"),
            _result("(constraints) revised\n"),
        ]
    )
    result = sleep(topic_dir=seeded_topic.topic_dir, backend=backend, dry_run=True)
    proposed = next(n for n in result.notes if n.startswith("proposed_state_md:"))
    assert f"# {drift_title}" in proposed
    assert "user-authored content the schema does not know about" in proposed


def test_sleep_preserved_drift_leaves_state_md_canonical_no_strict_regression(
    seeded_topic: SeededTopic,
) -> None:
    """After preserving drift, state.md round-trips as canonical (doctor --strict)."""
    drift_title = "X-orphan"
    drift_body = "user-authored content the schema does not know about\n"
    _seed_state_with_drift_section(seeded_topic, drift_title=drift_title, drift_body=drift_body)
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    assert is_canonical(paths.state_file(seeded_topic.topic_dir)) is True


# ---------------------------------------------------------------------------
# Supersession notes (ADR-0013)
# ---------------------------------------------------------------------------


def _note(date: str, tag: str) -> str:
    return f"> Updated {date}: previously {tag}-old; now {tag}-new. (evidence: raw/2026/{tag}.md)\n"


def _seed_state_with_section_body(
    seeded: SeededTopic,
    *,
    section_id: str,
    body: str,
) -> None:
    """Overwrite state.md so schema section ``section_id`` starts with ``body``.

    All other schema sections get an empty-ish body. Used to pre-seed
    supersession notes into a specific section before a sleep run.
    """
    schema = load_builtin(seeded.schema_name)
    sections = [
        StateSection(title=s.title, body=body if s.id == section_id else "\n")
        for s in schema.sections
    ]
    doc = StateDoc(
        frontmatter=StateFrontmatter(
            schema=seeded.schema_name,
            schema_version=schema.version,
            last_consolidated=None,
            entries_consolidated=0,
        ),
        sections=sections,
    )
    with topic_lock(seeded.topic_dir):
        write_state(paths.state_file(seeded.topic_dir), doc)


def test_sleep_preexisting_supersession_note_in_merged_section_survives(
    seeded_topic: SeededTopic,
) -> None:
    """Revision #3: a pre-existing ``> Updated`` note in an LLM-merged section
    survives a full sleep when the merge output preserves it (the prompt tells
    the model to) -- it is not stripped by the harness."""
    note = _note("2026-05-09", "leaning")
    # Seed the MERGED skills section with a pre-existing note, then have its
    # merge output preserve it (the prompt instructs the model to). The harness
    # must not strip it on the way into state.md.
    _seed_state_with_section_body(
        seeded_topic,
        section_id="skills_and_strengths",
        body="You are good at deep-focus work.\n\n" + note,
    )
    merged_skills = "You are good at deep-focus work and pairing.\n\n" + note
    backend = FakeBackend(
        headless_results=[
            _result(_job_profile_extract_payload(seeded_topic)),
            _result(merged_skills),  # skills draft preserves the note
            _result(merged_skills),  # skills revise preserves the note
            _result("(constraints) drafted body\n"),
            _result("(constraints) revised body\n"),
            _result("# Review\n\nok\n"),
        ]
    )
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    state_after = read_state(paths.state_file(seeded_topic.topic_dir))
    skills = next(s for s in state_after.sections if s.title == "Skills and strengths")
    assert "> Updated 2026-05-09:" in skills.body


def test_sleep_prunes_supersession_notes_to_five_newest_including_no_candidate_section(
    seeded_topic: SeededTopic,
) -> None:
    """Revision #6: pruning runs for a no-candidate section too. Seed
    ``current_leaning`` (which receives no candidate) with SIX notes; after
    sleep only the five newest-dated survive."""
    six_notes = (
        "You lean toward a team-lead role.\n\n"
        + _note("2026-01-01", "jan")
        + _note("2026-02-01", "feb")
        + _note("2026-03-01", "mar")
        + _note("2026-04-01", "apr")
        + _note("2026-05-01", "may")
        + _note("2026-06-01", "jun")
    )
    _seed_state_with_section_body(seeded_topic, section_id="current_leaning", body=six_notes)
    # Extract gives candidates only to skills_and_strengths; current_leaning is
    # skipped_no_candidates and carries its seeded body (6 notes) through the
    # prune pass.
    p0 = seeded_topic.pending_paths[0]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    payload = json.dumps({"skills_and_strengths": [{"text": "x", "evidence": rel0}]})
    backend = FakeBackend(
        headless_results=[
            _result(payload),
            _result("(skills) draft\n"),
            _result("(skills) revised\n"),
            _result("# Review\n\nok\n"),
        ]
    )
    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    state_after = read_state(paths.state_file(seeded_topic.topic_dir))
    leaning = next(s for s in state_after.sections if s.title == "Current leaning")
    note_dates = [
        ln.split()[2].rstrip(":") for ln in leaning.body.splitlines() if ln.startswith("> Updated ")
    ]
    # Five newest dates kept; the oldest (2026-01-01) dropped.
    assert note_dates == ["2026-02-01", "2026-03-01", "2026-04-01", "2026-05-01", "2026-06-01"]
    assert "2026-01-01" not in leaning.body


def test_sleep_merge_section_bad_evidence_aborts_cleanly_raws_pending_backup_present(
    seeded_topic: SeededTopic,
) -> None:
    """Revision #5: a candidate in an LLM-merged section citing evidence that is
    not a real pending raw (a hallucinated-but-regex-valid path) aborts the
    sleep at the merge stage -- raws stay PENDING, the pre-sleep backup remains,
    and state.md is untouched."""
    state_path = paths.state_file(seeded_topic.topic_dir)
    state_before = state_path.read_bytes()
    payload = json.dumps(
        {"skills_and_strengths": [{"text": "x", "evidence": "raw/2026/hallucinated.md"}]}
    )
    # Only the extract response is consumed: merge_section resolves candidate
    # evidence BEFORE any backend call, so it raises before drafting.
    backend = FakeBackend(headless_results=[_result(payload)])

    with pytest.raises(SleepError) as excinfo:
        sleep(topic_dir=seeded_topic.topic_dir, backend=backend)
    err = excinfo.value
    assert err.stage == "merge"
    # state.md byte-for-byte unchanged.
    assert state_path.read_bytes() == state_before
    # Raws still pending.
    pending_after = list_raw(seeded_topic.topic_dir, status=RawStatus.PENDING)
    assert len(pending_after) == 2
    # Backup was taken before merge and is an available recovery path.
    assert err.backup_path is not None
    assert err.backup_path.exists()


# ---------------------------------------------------------------------------
# Large-pending batching heads-up (informational)
# ---------------------------------------------------------------------------


def _two_batch_responses(seeded: SeededTopic) -> list[HeadlessResult]:
    """Responses for a 2-batch job-profile run.

    Two extract payloads (one per batch), then the per-section merge and
    critique responses. Batch 1's payload feeds the LLM-merged sections;
    batch 2's feeds the append-only ``evidence_log``.
    """
    paths_list = list(seeded.pending_paths)
    p0 = paths_list[0]
    p1 = paths_list[1] if len(paths_list) > 1 else paths_list[0]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    rel1 = f"raw/{p1.parent.name}/{p1.name}"
    payload0 = json.dumps(
        {
            "skills_and_strengths": [{"text": "solo deep-focus work", "evidence": rel0}],
            "hard_constraints": [{"text": "no relocation 2y", "evidence": rel0}],
        }
    )
    payload1 = json.dumps(
        {
            "evidence_log": [{"text": "Logged insight", "evidence": rel1}],
        }
    )
    return [
        _result(payload0),
        _result(payload1),
        _result("(skills) drafted body\n"),
        _result("(skills) revised body\n"),
        _result("(constraints) drafted body\n"),
        _result("(constraints) revised body\n"),
        _result("# Review\n\nLooks consistent.\n"),
    ]


def test_sleep_multi_batch_emits_batch_count_and_per_batch_progress_then_consolidates(
    seeded_topic: SeededTopic,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A small (patched) batch budget forces two extract batches; the preamble
    reports the batch count and extract emits per-batch progress, then the run
    consolidates normally."""
    # Each seeded body is "raw entry N\n" == 12 chars; budget 15 forces one
    # entry per batch (12 + 12 > 15).
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 15)
    captured: list[str] = []
    backend = FakeBackend(headless_results=_two_batch_responses(seeded_topic))

    with caplog.at_level(logging.INFO, logger="remory.sleep.orchestrator"):
        result = sleep(
            topic_dir=seeded_topic.topic_dir,
            backend=backend,
            progress=captured.append,
        )

    # Up-front informational heads-up naming the batch count (no "fail" wording).
    heads_up = [line for line in captured if "extracting in 2 batches" in line]
    assert len(heads_up) == 1
    assert "2 pending entries (24 chars)" in heads_up[0]
    assert "fail" not in heads_up[0]
    # Per-batch progress from extract itself.
    assert "Extracting batch 1/2…" in captured
    assert "Extracting batch 2/2…" in captured
    # Durable INFO record with the structured batch metric.
    info_records = [r for r in caplog.records if getattr(r, "batch_count", None) is not None]
    assert len(info_records) == 1
    rec = info_records[0]
    assert getattr(rec, "batch_count", None) == 2
    assert getattr(rec, "stage", None) == "extract"
    assert getattr(rec, "pending_count", None) == 2
    # Two backend extract calls (one per batch) were made.
    assert result.status is SleepStatus.SUCCESS
    assert result.consolidated_count == 2


def test_sleep_single_batch_emits_no_batch_heads_up_line(
    seeded_topic: SeededTopic,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Under the (default, large) budget everything fits in one batch, so no
    batch-count heads-up line and no batch INFO record."""
    captured: list[str] = []
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    with caplog.at_level(logging.INFO, logger="remory.sleep.orchestrator"):
        sleep(
            topic_dir=seeded_topic.topic_dir,
            backend=backend,
            progress=captured.append,
        )

    assert not any("extracting in" in line for line in captured)
    assert not any(getattr(r, "batch_count", None) is not None for r in caplog.records)


def test_sleep_multi_batch_with_single_oversized_entry_notes_it_may_still_fail(
    seeded_topic_factory: Callable[..., SeededTopic],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When one raw entry's own body exceeds a batch budget, the heads-up still
    flags that extraction may fail for it (bodies are never sub-split)."""
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 30)
    seeded = seeded_topic_factory(pending_count=1)
    # Add one oversized pending entry (body > budget) after the small one.
    big_body = "x" * 100
    with topic_lock(seeded.topic_dir):
        write_raw(
            seeded.topic_dir,
            frontmatter=RawFrontmatter(
                created=datetime(2026, 5, 9, 9, 30, tzinfo=UTC),
                source=RawSource.CHAT,
                status=RawStatus.PENDING,
                session_id="sess-big",
            ),
            body=big_body,
        )
    captured: list[str] = []
    # Empty extract payloads per batch -> no candidates -> no merge calls; a
    # single critique response completes the (merge_and_critique) run.
    backend = FakeBackend(
        headless_results=[
            _result("{}"),
            _result("{}"),
            _result("# Review\n\nok\n"),
        ]
    )

    sleep(topic_dir=seeded.topic_dir, backend=backend, progress=captured.append)

    heads_up = [line for line in captured if "extracting in 2 batches" in line]
    assert len(heads_up) == 1
    assert "One entry is itself oversized" in heads_up[0]
    assert "extraction may still fail for it." in heads_up[0]
    # The oversized body length (stored with a trailing newline) is reported.
    assert f"({len(big_body) + 1} chars)" in heads_up[0]


def test_sleep_lone_oversized_entry_emits_caveat_only_no_batch_line(
    seeded_topic_factory: Callable[..., SeededTopic],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A SINGLE pending entry larger than one batch (total still under the 200k
    warn threshold) has batch_count == 1, so the "extracting in K batches" line
    is absent, but the oversized-entry caveat must still fire -- it is the one
    failure mode batching can't fix."""
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 30)
    seeded = seeded_topic_factory(pending_count=0)
    big_body = "x" * 100
    with topic_lock(seeded.topic_dir):
        write_raw(
            seeded.topic_dir,
            frontmatter=RawFrontmatter(
                created=datetime(2026, 5, 9, 9, 30, tzinfo=UTC),
                source=RawSource.CHAT,
                status=RawStatus.PENDING,
                session_id="sess-big",
            ),
            body=big_body,
        )
    captured: list[str] = []
    # Empty extract payload -> no candidates -> no merge calls; one critique
    # response completes the (merge_and_critique) run.
    backend = FakeBackend(
        headless_results=[
            _result("{}"),
            _result("# Review\n\nok\n"),
        ]
    )

    with caplog.at_level(logging.INFO, logger="remory.sleep.orchestrator"):
        sleep(topic_dir=seeded.topic_dir, backend=backend, progress=captured.append)

    caveat = [line for line in captured if "One entry is itself oversized" in line]
    assert len(caveat) == 1
    assert "extraction may still fail for it." in caveat[0]
    assert f"({len(big_body) + 1} chars)" in caveat[0]
    # batch_count == 1: no "extracting in K batches" phrasing anywhere.
    assert not any("extracting in" in line for line in captured)
    info_records = [r for r in caplog.records if getattr(r, "batch_count", None) is not None]
    assert len(info_records) == 1
    assert getattr(info_records[0], "batch_count", None) == 1


# ---------------------------------------------------------------------------
# claude_cwd threading (subagent discovery fix)
# ---------------------------------------------------------------------------


def test_sleep_runs_every_headless_call_in_claude_cwd(
    seeded_topic: SeededTopic,
) -> None:
    """Every extract/merge/critique headless call runs in ``claude_cwd``.

    Regression for "agent 'extractor' not found": the sleep pipeline must
    run the ``claude`` subprocess in the Remory data-dir root so its
    subagents at ``<data_dir>/.claude/agents/`` resolve regardless of the
    shell cwd ``remory sleep`` was launched from.
    """
    data_dir_root = seeded_topic.topic_dir.parent
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    sleep(
        topic_dir=seeded_topic.topic_dir,
        backend=backend,
        claude_cwd=data_dir_root,
    )

    # 6 calls: extract + 2*(merge draft+revise) + critique. Append-only is
    # mechanical (no backend call).
    assert len(backend.headless_calls) == 6
    assert [c["cwd"] for c in backend.headless_calls] == [data_dir_root] * 6


def test_sleep_default_claude_cwd_none_leaves_headless_cwd_unset(
    seeded_topic: SeededTopic,
) -> None:
    """Omitting ``claude_cwd`` preserves today's behaviour (cwd stays None)."""
    backend = FakeBackend(headless_results=_all_responses_for_full_pipeline(seeded_topic))

    sleep(topic_dir=seeded_topic.topic_dir, backend=backend)

    assert backend.headless_calls
    assert all(c["cwd"] is None for c in backend.headless_calls)


def test_extract_forwards_cwd_to_backend_headless(
    seeded_topic: SeededTopic,
) -> None:
    topic = load_topic(seeded_topic.topic_dir)
    pending = list_raw(seeded_topic.topic_dir, status=RawStatus.PENDING)
    marker = Path("/data-dir-root")
    backend = FakeBackend(headless_results=[_result(_job_profile_extract_payload(seeded_topic))])

    extract_fn(backend=backend, topic=topic, pending=pending, cwd=marker)

    assert backend.headless_calls
    assert all(c["cwd"] == marker for c in backend.headless_calls)


def test_merge_section_forwards_cwd_to_backend_headless(
    seeded_topic: SeededTopic,
) -> None:
    topic = load_topic(seeded_topic.topic_dir)
    section = next(s for s in topic.schema.sections if not s.append_only)
    p0 = seeded_topic.pending_paths[0]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    candidate = ExtractCandidate(text="x", evidence=rel0)
    raw_lookup = {rel0: read_raw(p0)}
    marker = Path("/data-dir-root")
    backend = FakeBackend(headless_results=[_result("body\n"), _result("revised\n")])

    merge_section(
        backend=backend,
        section=section,
        current_text="",
        candidates=[candidate],
        raw_lookup=raw_lookup,
        persona=topic.schema.persona,
        knobs=topic.meta.knobs,
        revise=True,
        cwd=marker,
    )

    # Draft + revise -> both calls carry the cwd.
    assert len(backend.headless_calls) == 2
    assert all(c["cwd"] == marker for c in backend.headless_calls)


def test_write_review_forwards_cwd_to_backend_headless(
    seeded_topic: SeededTopic,
    tmp_path: Path,
) -> None:
    topic = load_topic(seeded_topic.topic_dir)
    marker = Path("/data-dir-root")
    backend = FakeBackend(headless_results=[_result("# Review\n\nok\n")])

    write_review(
        backend=backend,
        topic=topic,
        state_md_text="# X\n\nbody\n",
        review_path=tmp_path / "_review.md",
        cwd=marker,
    )

    assert len(backend.headless_calls) == 1
    assert backend.headless_calls[0]["cwd"] == marker


# ---------------------------------------------------------------------------
# SectionOutcome / SleepResult sanity
# ---------------------------------------------------------------------------


def test_section_outcome_dataclass_is_frozen() -> None:
    """Frozen dataclasses raise FrozenInstanceError on attribute assignment."""
    from dataclasses import FrozenInstanceError

    o = SectionOutcome(section_id="x", candidates_count=0, action="llm_merge")
    with pytest.raises(FrozenInstanceError):
        o.section_id = "y"  # type: ignore[misc] # frozen-dataclass write probe
