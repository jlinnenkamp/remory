"""Unit tests for ``remory.sleep.extract``."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from remory.backends.base import (
    BackendInvocationError,
    BackendOutputError,
    HeadlessMeta,
    HeadlessResult,
)
from remory.locking import topic_lock
from remory.raw import RawEntry, RawFrontmatter, RawSource, RawStatus, read_raw, write_raw
from remory.schema import load_builtin
from remory.sleep import extract as extract_mod
from remory.sleep.extract import (
    ExtractCandidate,
    ExtractError,
    ExtractResult,
    _merge_results,  # pyright: ignore[reportPrivateUsage]
    _partition_by_chars,  # pyright: ignore[reportPrivateUsage]
    extract,
    extract_batch_count,
    oversized_entries,
)
from remory.topic import Knobs, Topic, TopicMeta
from tests.fakes.fake_backend import FakeBackend

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock only")


def _make_topic(tmp_path: Path) -> Topic:
    schema = load_builtin("job-profile")
    meta = TopicMeta(
        schema="job-profile",
        schema_version=1,
        created=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        knobs=Knobs(tone="warm", strictness="balanced"),
    )
    return Topic(name="job-profile", dir=tmp_path, meta=meta, schema=schema)


def _seed_pending_raw(topic_dir: Path, when: datetime) -> Path:
    fm = RawFrontmatter(
        created=when,
        source=RawSource.CHAT,
        status=RawStatus.PENDING,
        session_id="s",
    )
    with topic_lock(topic_dir):
        return write_raw(topic_dir, frontmatter=fm, body="body")


def _result(text: str) -> HeadlessResult:
    return HeadlessResult(
        text=text,
        session_id="s",
        duration_ms=1,
        num_turns=1,
        stop_reason="end_turn",
        meta=HeadlessMeta(raw_envelope=None),
    )


def _good_payload() -> str:
    return json.dumps(
        {
            "skills_and_strengths": [
                {
                    "text": "User prefers solo deep-focus work",
                    "evidence": "raw/2026/2026-05-09-0930.md",
                }
            ],
            "hard_constraints": [],
        }
    )


def test_extract_happy_path_validates_against_schema_section_ids(tmp_path: Path) -> None:
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    assert raw_path.name == "2026-05-09-0930.md"
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    backend = FakeBackend(headless_results=[_result(_good_payload())])
    result = extract(backend=backend, topic=topic, pending=pending)
    skills = result.for_section("skills_and_strengths")
    assert len(skills) == 1
    assert skills[0].text == "User prefers solo deep-focus work"
    assert skills[0].evidence == "raw/2026/2026-05-09-0930.md"
    # Empty section is preserved as empty tuple.
    assert result.for_section("hard_constraints") == ()
    # for_section on a section the LLM omitted entirely returns empty.
    assert result.for_section("evidence_log") == ()


def test_extract_unknown_section_id_raises_extract_error(tmp_path: Path) -> None:
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    bad_payload = json.dumps(
        {"not_a_real_section": [{"text": "x", "evidence": "raw/2026/2026-05-09-0930.md"}]}
    )
    backend = FakeBackend(headless_results=[_result(bad_payload)])
    with pytest.raises(ExtractError, match="unknown section id"):
        extract(backend=backend, topic=topic, pending=pending)


def test_extract_invalid_json_retries_once_with_stricter_then_succeeds(
    tmp_path: Path,
) -> None:
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    backend = FakeBackend(
        headless_results=[
            _result("not json at all"),
            _result(_good_payload()),
        ]
    )
    result = extract(backend=backend, topic=topic, pending=pending)
    assert len(result.for_section("skills_and_strengths")) == 1
    # Second call's prompt must have used the stricter clamp.
    second_prompt = backend.headless_calls[1]["prompt"]
    assert isinstance(second_prompt, str)
    assert "ONLY a JSON object" in second_prompt
    first_prompt = backend.headless_calls[0]["prompt"]
    assert isinstance(first_prompt, str)
    assert "ONLY a JSON object" not in first_prompt


def test_extract_invalid_json_twice_raises_extract_error(tmp_path: Path) -> None:
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    backend = FakeBackend(
        headless_results=[
            _result("garbage 1"),
            _result("garbage 2"),
        ]
    )
    with pytest.raises(ExtractError, match="malformed"):
        extract(backend=backend, topic=topic, pending=pending)
    assert len(backend.headless_calls) == 2


def test_extract_passes_only_pending_entries_to_backend(tmp_path: Path) -> None:
    """Precondition: ``extract`` is the seam; orchestrator pre-filters PENDING.

    A non-PENDING entry in the input list raises before we touch the backend.
    """
    topic = _make_topic(tmp_path)
    consolidated_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 8, 9, 30, tzinfo=UTC))
    from remory.raw import mark_status, read_raw

    with topic_lock(tmp_path):
        mark_status([read_raw(consolidated_path)], RawStatus.CONSOLIDATED)
    pending_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))

    consolidated_entry = read_raw(consolidated_path)
    pending_entry = read_raw(pending_path)
    assert consolidated_entry.frontmatter.status is RawStatus.CONSOLIDATED
    assert pending_entry.frontmatter.status is RawStatus.PENDING

    backend = FakeBackend(headless_results=[_result(_good_payload())])
    with pytest.raises(ExtractError, match="not PENDING"):
        extract(backend=backend, topic=topic, pending=[pending_entry, consolidated_entry])
    # Backend must NOT have been invoked once we discovered the bad input.
    assert backend.headless_calls == []


def test_extract_empty_pending_precondition_violated_raises(tmp_path: Path) -> None:
    topic = _make_topic(tmp_path)
    backend = FakeBackend(headless_results=[])
    with pytest.raises(ExtractError, match="non-empty"):
        extract(backend=backend, topic=topic, pending=[])
    assert backend.headless_calls == []


def test_extract_invocation_error_retries_three_times_then_raises(tmp_path: Path) -> None:
    """tenacity wraps invocation failures at 3 attempts; the wrapped error propagates."""
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    backend = FakeBackend(
        headless_results=[
            BackendInvocationError("boom 1", exit_code=1),
            BackendInvocationError("boom 2", exit_code=1),
            BackendInvocationError("boom 3", exit_code=1),
        ]
    )
    with pytest.raises(BackendInvocationError):
        extract(backend=backend, topic=topic, pending=pending)
    assert len(backend.headless_calls) == 3


def test_extract_invocation_error_then_succeeds_within_three_attempts(tmp_path: Path) -> None:
    """Two invocation failures then a success: tenacity actually retries.

    Proves the policy retries (rather than stopping on first failure).
    """
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    backend = FakeBackend(
        headless_results=[
            BackendInvocationError("boom 1", exit_code=1),
            BackendInvocationError("boom 2", exit_code=1),
            _result(_good_payload()),
        ]
    )
    result = extract(backend=backend, topic=topic, pending=pending)
    assert len(backend.headless_calls) == 3
    assert "skills_and_strengths" in result.candidates_by_section


def test_extract_candidate_evidence_regex_rejects_invalid_path() -> None:
    """D9 wire-format guard at model-validate time."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ExtractCandidate(text="x", evidence="not/a/raw/path.txt")


def test_extract_candidate_evidence_regex_accepts_valid_path() -> None:
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    assert candidate.evidence == "raw/2026/2026-05-09-0930.md"


def test_extract_invocation_then_output_error_raises_extract_error(tmp_path: Path) -> None:
    """If invocation retries succeed but output still bad after stricter, ExtractError."""
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    # The hand-handler runs after invocation-retries succeed (returns malformed
    # text). One retry with stricter -> still malformed -> ExtractError.
    backend = FakeBackend(
        headless_results=[
            _result("malformed 1"),
            _result("malformed 2"),
        ]
    )
    with pytest.raises(ExtractError):
        extract(backend=backend, topic=topic, pending=pending)


def test_extract_output_error_in_orchestrator_does_not_retry_via_tenacity(
    tmp_path: Path,
) -> None:
    """``BackendOutputError`` is not in the tenacity retry filter; only stricter handles it."""
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    from remory.raw import read_raw

    pending = [read_raw(raw_path)]
    # Three malformed responses -> first triggers stricter; second is the
    # stricter call's response; both fail. We must have exactly 2 calls
    # (NOT 3+ from tenacity retries).
    backend = FakeBackend(
        headless_results=[
            BackendOutputError("output bad 1"),  # tenacity-level: NOT retried
            _result(_good_payload()),  # would only fire if tenacity retried
        ]
    )
    # Because BackendOutputError is raised by the backend (not by our parsing
    # post-invocation), the invocation-retries loop will see it and stop. The
    # hand-handler is for parsing failures, not invocation-time output errors.
    # We assert the call shape: BackendOutputError surfaces directly.
    with pytest.raises(BackendOutputError):
        extract(backend=backend, topic=topic, pending=pending)
    assert len(backend.headless_calls) == 1


# ---------------------------------------------------------------------------
# Batching
# ---------------------------------------------------------------------------


def _plain_entry(body: str, *, name: str = "2026-05-09-0930.md") -> RawEntry:
    """Build a RawEntry off disk for the pure-helper tests (body drives size)."""
    fm = RawFrontmatter(
        created=datetime(2026, 5, 9, 9, 30, tzinfo=UTC),
        source=RawSource.INGESTED,
        status=RawStatus.PENDING,
    )
    return RawEntry(path=Path("raw") / "2026" / name, frontmatter=fm, body=body)


def _skills_payload(rel: str, text: str) -> str:
    return json.dumps({"skills_and_strengths": [{"text": text, "evidence": rel}]})


def test_extract_single_batch_makes_exactly_one_backend_call_and_result_matches(
    tmp_path: Path,
) -> None:
    """Regression: with one batch, extract is byte-identical to the pre-batching
    single call -- exactly one backend call, same result."""
    topic = _make_topic(tmp_path)
    raw_path = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    pending = [read_raw(raw_path)]
    backend = FakeBackend(headless_results=[_result(_good_payload())])

    result = extract(backend=backend, topic=topic, pending=pending)

    assert len(backend.headless_calls) == 1
    skills = result.for_section("skills_and_strengths")
    assert len(skills) == 1
    assert skills[0].text == "User prefers solo deep-focus work"
    assert skills[0].evidence == "raw/2026/2026-05-09-0930.md"
    assert result.for_section("hard_constraints") == ()


def test_extract_multi_batch_makes_one_call_per_batch_and_unions_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A small budget forces two batches; extract calls the backend once per
    batch and unions same-section candidates in chronological/batch order."""
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 6)
    topic = _make_topic(tmp_path)
    p0 = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    p1 = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 40, tzinfo=UTC))
    pending = [read_raw(p0), read_raw(p1)]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    rel1 = f"raw/{p1.parent.name}/{p1.name}"
    backend = FakeBackend(
        headless_results=[
            _result(_skills_payload(rel0, "first")),
            _result(_skills_payload(rel1, "second")),
        ]
    )

    result = extract(backend=backend, topic=topic, pending=pending)

    assert len(backend.headless_calls) == 2
    skills = result.for_section("skills_and_strengths")
    assert [c.text for c in skills] == ["first", "second"]
    assert [c.evidence for c in skills] == [rel0, rel1]


def test_extract_one_malformed_batch_aborts_whole_extract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch that stays malformed after its stricter retry raises
    ExtractError, aborting the whole (multi-batch) extract."""
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 6)
    topic = _make_topic(tmp_path)
    p0 = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    p1 = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 40, tzinfo=UTC))
    pending = [read_raw(p0), read_raw(p1)]
    backend = FakeBackend(
        headless_results=[
            _result("garbage 1"),
            _result("garbage 2"),
        ]
    )

    with pytest.raises(ExtractError, match="malformed"):
        extract(backend=backend, topic=topic, pending=pending)
    # Batch 1 exhausted its two attempts; batch 2 was never reached.
    assert len(backend.headless_calls) == 2


def test_extract_emits_per_batch_progress_strings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 6)
    topic = _make_topic(tmp_path)
    p0 = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    p1 = _seed_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 40, tzinfo=UTC))
    pending = [read_raw(p0), read_raw(p1)]
    rel0 = f"raw/{p0.parent.name}/{p0.name}"
    rel1 = f"raw/{p1.parent.name}/{p1.name}"
    backend = FakeBackend(
        headless_results=[
            _result(_skills_payload(rel0, "first")),
            _result(_skills_payload(rel1, "second")),
        ]
    )
    captured: list[str] = []

    extract(backend=backend, topic=topic, pending=pending, progress=captured.append)

    assert "Extracting batch 1/2…" in captured
    assert "Extracting batch 2/2…" in captured


def test_partition_by_chars_greedy_accumulates_in_order_under_budget() -> None:
    entries = [_plain_entry("aaa"), _plain_entry("bbb"), _plain_entry("ccc")]
    batches = _partition_by_chars(entries, budget=6)
    assert [[e.body for e in b] for b in batches] == [["aaa", "bbb"], ["ccc"]]


def test_partition_by_chars_single_over_budget_entry_gets_its_own_batch() -> None:
    entries = [_plain_entry("aa"), _plain_entry("x" * 100), _plain_entry("bb")]
    batches = _partition_by_chars(entries, budget=5)
    assert [[e.body for e in b] for b in batches] == [["aa"], ["x" * 100], ["bb"]]


def test_partition_by_chars_empty_input_returns_no_batches() -> None:
    assert _partition_by_chars([], budget=10) == []


def test_extract_batch_count_reads_module_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [_plain_entry("aaa"), _plain_entry("bbb"), _plain_entry("ccc")]
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 6)
    assert extract_batch_count(entries) == 2
    # Empty pending still reports at least one batch.
    assert extract_batch_count([]) == 1


def test_oversized_entries_flags_bodies_over_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    small = _plain_entry("aa", name="2026-05-09-0930.md")
    big = _plain_entry("x" * 50, name="2026-05-09-0940.md")
    monkeypatch.setattr(extract_mod, "EXTRACT_BATCH_CHARS", 10)
    assert oversized_entries([small, big]) == [big]


def test_merge_results_concatenates_same_section_candidates_in_order() -> None:
    a = ExtractResult(
        candidates_by_section={
            "s": (ExtractCandidate(text="a1", evidence="raw/2026/a.md"),),
        }
    )
    b = ExtractResult(
        candidates_by_section={
            "s": (ExtractCandidate(text="b1", evidence="raw/2026/b.md"),),
            "t": (ExtractCandidate(text="t1", evidence="raw/2026/c.md"),),
        }
    )
    merged = _merge_results([a, b])
    assert [c.text for c in merged.for_section("s")] == ["a1", "b1"]
    assert [c.text for c in merged.for_section("t")] == ["t1"]
