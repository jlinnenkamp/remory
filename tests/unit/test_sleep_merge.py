"""Unit tests for ``remory.sleep.merge``."""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from remory.backends.base import HeadlessMeta, HeadlessResult
from remory.locking import topic_lock
from remory.raw import RawEntry, RawFrontmatter, RawSource, RawStatus, read_raw, write_raw
from remory.schema import SchemaSection, load_builtin
from remory.sleep.extract import ExtractCandidate
from remory.sleep.merge import (
    MergeError,
    _degenerate_reason,
    append_only_merge,
    merge_section,
)
from remory.topic import Knobs
from tests.fakes.fake_backend import FakeBackend

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock only")


_KNOBS = Knobs(tone="warm", strictness="balanced")


def _result(text: str) -> HeadlessResult:
    return HeadlessResult(
        text=text,
        session_id="s",
        duration_ms=1,
        num_turns=1,
        stop_reason="end_turn",
        meta=HeadlessMeta(raw_envelope=None),
    )


def _skills_section() -> SchemaSection:
    return load_builtin("job-profile").sections[0]


def _evidence_log_section() -> SchemaSection:
    schema = load_builtin("job-profile")
    return next(s for s in schema.sections if s.id == "evidence_log")


def _make_pending_raw(topic_dir: Path, when: datetime) -> RawEntry:
    fm = RawFrontmatter(
        created=when,
        source=RawSource.CHAT,
        status=RawStatus.PENDING,
        session_id="s",
    )
    with topic_lock(topic_dir):
        path = write_raw(topic_dir, frontmatter=fm, body="b")
    return read_raw(path)


def _lookup(entries: list[RawEntry]) -> dict[str, RawEntry]:
    out: dict[str, RawEntry] = {}
    for e in entries:
        rel = f"raw/{e.path.parent.name}/{e.path.name}"
        out[rel] = e
    return out


def _merge_lookup(
    evidence: str = "raw/2026/2026-05-09-0930.md",
    *,
    created: datetime | None = None,
) -> dict[str, RawEntry]:
    """Build a ``raw_lookup`` for ``merge_section`` resolving ``evidence``.

    The synthetic path is shaped so ``raw/<parent>/<name>`` == ``evidence``.
    No file is written: ``merge_section`` only reads ``frontmatter.created`` to
    date the supersession note (:class:`MergeCandidateView`).
    """
    _, year, name = evidence.split("/")
    entry = RawEntry(
        path=Path("/topic/raw") / year / name,
        frontmatter=RawFrontmatter(
            created=created or datetime(2026, 5, 9, 9, 30, tzinfo=UTC),
            source=RawSource.CHAT,
            status=RawStatus.PENDING,
            session_id="s",
        ),
        body="b",
    )
    return {evidence: entry}


# ---------------------------------------------------------------------------
# _degenerate_reason
# ---------------------------------------------------------------------------


def test_degenerate_reason_empty_string_is_rejected() -> None:
    assert _degenerate_reason("") == "empty or whitespace-only"


def test_degenerate_reason_whitespace_only_is_rejected() -> None:
    assert _degenerate_reason("  \n\t\n  ") == "empty or whitespace-only"


def test_degenerate_reason_bare_hash_without_trailing_space_passes() -> None:
    # The parser's section boundary requires ``"# "`` (trailing space). A bare
    # ``"#"`` is body, not a boundary, so _degenerate_reason mirrors that and
    # does NOT flag it.
    assert _degenerate_reason("#\n") is None


def test_degenerate_reason_hashtag_word_without_trailing_space_passes() -> None:
    # ``"#tag"`` is likewise not a parser boundary (no trailing space).
    assert _degenerate_reason("#tag is fine\n") is None


def test_degenerate_reason_leading_heading_line_is_rejected() -> None:
    assert _degenerate_reason("# Heading\n\nsome body\n") == "contains a Markdown heading line"


def test_degenerate_reason_mid_body_heading_line_is_rejected() -> None:
    # Prose first line passes a first-line-only check, but a later ``# `` line
    # is a section boundary the parser would re-split on -- degenerate.
    text = "You are good at deep-focus work.\n\n# What changed recently\nYou paired more.\n"
    assert _degenerate_reason(text) == "contains a Markdown heading line"


def test_degenerate_reason_heading_inside_fenced_code_block_passes() -> None:
    # A ``# comment`` line inside a fenced code block is body, not a heading
    # (fence-aware, matching the parser).
    text = "Here is a snippet:\n\n```python\n# not a heading\nx = 1\n```\n"
    assert _degenerate_reason(text) is None


def test_degenerate_reason_valid_prose_passes() -> None:
    assert _degenerate_reason("You are good at deep-focus work.\n") is None


def test_degenerate_reason_valid_bulleted_list_passes() -> None:
    assert _degenerate_reason("- one thing\n- another thing\n") is None


# ---------------------------------------------------------------------------
# merge_section
# ---------------------------------------------------------------------------


def test_merge_section_passes_only_one_section_text_to_backend() -> None:
    backend = FakeBackend(headless_results=[_result("rewritten body\n")])
    section = _skills_section()
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=section,
        current_text="OLD_BODY_MARKER",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    assert out == "rewritten body\n"
    assert len(backend.headless_calls) == 1
    prompt = backend.headless_calls[0]["prompt"]
    assert isinstance(prompt, str)
    # The prompt contains THIS section's marker and not any other section's
    # title -- section isolation enforced via MergeContext.
    assert "OLD_BODY_MARKER" in prompt
    assert "Skills and strengths" in prompt
    assert "Hard constraints" not in prompt
    assert "Evidence log" not in prompt


def test_merge_section_revise_invokes_backend_twice() -> None:
    backend = FakeBackend(
        headless_results=[
            _result("draft body\n"),
            _result("revised body\n"),
        ]
    )
    section = _skills_section()
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=section,
        current_text="",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=True,
    )
    assert out == "revised body\n"
    assert len(backend.headless_calls) == 2
    second = backend.headless_calls[1]["prompt"]
    assert isinstance(second, str)
    # The revise prompt sees the draft.
    assert "draft body" in second


def test_merge_section_no_candidates_precondition_violated_raises() -> None:
    backend = FakeBackend(headless_results=[])
    with pytest.raises(MergeError, match="no candidates"):
        merge_section(
            backend=backend,
            section=_skills_section(),
            current_text="",
            candidates=[],
            raw_lookup=_merge_lookup(),
            persona="P",
            knobs=_KNOBS,
            revise=False,
        )
    assert backend.headless_calls == []


def test_merge_section_append_only_precondition_violated_raises() -> None:
    backend = FakeBackend(headless_results=[])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    with pytest.raises(MergeError, match="append_only"):
        merge_section(
            backend=backend,
            section=_evidence_log_section(),
            current_text="",
            candidates=[candidate],
            raw_lookup=_merge_lookup(),
            persona="P",
            knobs=_KNOBS,
            revise=False,
        )
    assert backend.headless_calls == []


def test_merge_section_valid_first_try_returns_unchanged_with_one_call() -> None:
    backend = FakeBackend(headless_results=[_result("You are good at deep-focus work.\n")])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    assert out == "You are good at deep-focus work.\n"
    assert len(backend.headless_calls) == 1


def test_merge_section_empty_first_then_valid_on_stricter_retry_returns_valid() -> None:
    backend = FakeBackend(
        headless_results=[
            _result("   \n"),  # degenerate: whitespace-only
            _result("You are good at deep-focus work.\n"),  # valid on stricter retry
        ]
    )
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    assert out == "You are good at deep-focus work.\n"
    assert len(backend.headless_calls) == 2
    second = backend.headless_calls[1]["prompt"]
    assert isinstance(second, str)
    # The stricter clamp text is present on the retry prompt.
    assert "your previous attempt was empty, OR contained a Markdown heading" in second


def test_merge_section_leading_heading_first_then_valid_on_retry_returns_valid() -> None:
    backend = FakeBackend(
        headless_results=[
            _result("# Skills\n\nsome body\n"),  # degenerate: leading heading
            _result("You are good at deep-focus work.\n"),  # valid on stricter retry
        ]
    )
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    assert out == "You are good at deep-focus work.\n"
    assert len(backend.headless_calls) == 2


def test_merge_section_degenerate_on_both_attempts_raises_merge_error() -> None:
    backend = FakeBackend(
        headless_results=[
            _result(""),  # degenerate first
            _result("# Still just a heading\n"),  # degenerate on stricter retry
        ]
    )
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    with pytest.raises(MergeError, match="degenerate output after stricter retry"):
        merge_section(
            backend=backend,
            section=_skills_section(),
            current_text="OLD",
            candidates=[candidate],
            raw_lookup=_merge_lookup(),
            persona="P",
            knobs=_KNOBS,
            revise=False,
        )
    assert len(backend.headless_calls) == 2


def test_merge_section_revise_empty_then_valid_returns_valid_revise_output() -> None:
    backend = FakeBackend(
        headless_results=[
            _result("valid draft body\n"),  # draft: valid first try
            _result("  \n"),  # revise: degenerate first
            _result("revised body\n"),  # revise: valid on stricter retry
        ]
    )
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=True,
    )
    assert out == "revised body\n"
    assert len(backend.headless_calls) == 3


def test_merge_section_mid_body_heading_first_then_valid_on_retry_returns_valid() -> None:
    # First line is prose (would pass a first-line-only check) but a later
    # ``# `` line is a section boundary -- degenerate, triggers stricter retry.
    backend = FakeBackend(
        headless_results=[
            _result("You are good.\n\n# What changed recently\nYou paired more.\n"),
            _result("You are good at deep-focus work.\n"),  # valid on stricter retry
        ]
    )
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    assert out == "You are good at deep-focus work.\n"
    assert len(backend.headless_calls) == 2


def test_merge_section_fenced_hash_is_not_degenerate_passes_through_unchanged() -> None:
    # A ``# comment`` line inside a fenced code block is body, not a heading;
    # the output is accepted on the first call, unchanged.
    body = "Here is a snippet:\n\n```python\n# not a heading\nx = 1\n```\n"
    backend = FakeBackend(headless_results=[_result(body)])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    assert out == body
    assert len(backend.headless_calls) == 1


def test_merge_section_revise_uses_recovered_draft_not_degenerate_first_draft() -> None:
    # Draft is degenerate on the first attempt and recovers on the stricter
    # retry. The revise prompt must see the RECOVERED draft, never the
    # rejected first one -- this pins the draft-recovery-before-revise ordering.
    backend = FakeBackend(
        headless_results=[
            _result("# DEGENERATE_DRAFT_MARKER\n"),  # draft: degenerate (leading heading)
            _result("RECOVERED_DRAFT_MARKER prose body\n"),  # draft: valid on stricter retry
            _result("final revised body\n"),  # revise: valid first try
        ]
    )
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=True,
    )
    assert out == "final revised body\n"
    assert len(backend.headless_calls) == 3
    revise_prompt = backend.headless_calls[2]["prompt"]
    assert isinstance(revise_prompt, str)
    assert "RECOVERED_DRAFT_MARKER" in revise_prompt
    assert "DEGENERATE_DRAFT_MARKER" not in revise_prompt


def test_merge_section_prompt_includes_candidate_evidence_date() -> None:
    """The merge prompt renders each candidate's resolved evidence date so the
    model can date a supersession note to when the change happened (ADR-0013)."""
    backend = FakeBackend(headless_results=[_result("rewritten body\n")])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(created=datetime(2026, 5, 9, 9, 30, tzinfo=UTC)),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    prompt = backend.headless_calls[0]["prompt"]
    assert isinstance(prompt, str)
    assert "dated 2026-05-09" in prompt


def test_merge_section_supersession_instruction_present_when_flag_true() -> None:
    backend = FakeBackend(headless_results=[_result("rewritten body\n")])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    section = _skills_section()
    assert section.supersession_notes is True
    merge_section(
        backend=backend,
        section=section,
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    prompt = backend.headless_calls[0]["prompt"]
    assert isinstance(prompt, str)
    assert "> Updated <date>: previously <old, brief>; now <new, brief>." in prompt
    assert "Preserve every existing `> Updated <date>:` line" in prompt


def test_merge_section_supersession_instruction_absent_when_flag_false() -> None:
    backend = FakeBackend(headless_results=[_result("rewritten body\n")])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    section = _skills_section().model_copy(update={"supersession_notes": False})
    merge_section(
        backend=backend,
        section=section,
        current_text="OLD",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    prompt = backend.headless_calls[0]["prompt"]
    assert isinstance(prompt, str)
    assert "> Updated <date>:" not in prompt
    assert "you refined your thinking" not in prompt
    # The dated evidence line is still rendered regardless of the flag.
    assert "dated 2026-05-09" in prompt


def test_merge_section_body_with_supersession_note_survives_merge_unchanged() -> None:
    """A model body carrying a ``> Updated`` note is not degenerate (it is a
    ``>`` blockquote, not a ``# `` heading), so it passes through verbatim."""
    body = (
        "You lean toward a team-lead role.\n\n"
        "> Updated 2026-05-09: previously you leaned toward autonomy; now you "
        "lean toward a team-lead role. (evidence: raw/2026/2026-05-09-0930.md)\n"
    )
    backend = FakeBackend(headless_results=[_result(body)])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/2026-05-09-0930.md")
    out = merge_section(
        backend=backend,
        section=_skills_section(),
        current_text="You lean toward autonomy.\n",
        candidates=[candidate],
        raw_lookup=_merge_lookup(),
        persona="P",
        knobs=_KNOBS,
        revise=False,
    )
    assert out == body
    assert len(backend.headless_calls) == 1


def test_merge_section_evidence_not_in_raw_lookup_raises_merge_error() -> None:
    """Revision #5: a candidate citing evidence absent from ``raw_lookup`` (a
    hallucinated-but-regex-valid path) aborts before any backend call, mirroring
    append_only_merge's unknown-evidence case."""
    backend = FakeBackend(headless_results=[_result("rewritten body\n")])
    candidate = ExtractCandidate(text="x", evidence="raw/2026/hallucinated.md")
    with pytest.raises(MergeError, match="unknown evidence"):
        merge_section(
            backend=backend,
            section=_skills_section(),
            current_text="OLD",
            candidates=[candidate],
            raw_lookup=_merge_lookup(),  # only resolves the default path
            persona="P",
            knobs=_KNOBS,
            revise=False,
        )
    assert backend.headless_calls == []


# ---------------------------------------------------------------------------
# append_only_merge
# ---------------------------------------------------------------------------


def test_append_only_merge_format_includes_iso_date_and_evidence_label(
    tmp_path: Path,
) -> None:
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    candidate = ExtractCandidate(
        text="solid finding",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=[candidate],
        raw_lookup=_lookup([raw]),
    )
    assert out.startswith("- 2026-05-09: solid finding (evidence: raw/2026/2026-05-09-0930.md)")


def test_append_only_merge_date_uses_utc_not_local_tz(tmp_path: Path) -> None:
    """``created`` in a non-UTC tz where local day != UTC day must render the UTC date.

    A naive implementation that calls ``created.date()`` would render the local
    day. The producer is contracted to call ``astimezone(UTC).strftime(...)``.
    """
    # 2026-05-09 01:30 in Asia/Tokyo (+09:00) -> 2026-05-08 16:30 UTC.
    tokyo = timezone(timedelta(hours=9))
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 1, 30, tzinfo=tokyo))
    candidate = ExtractCandidate(
        text="datebound",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=[candidate],
        raw_lookup=_lookup([raw]),
    )
    # UTC date is May 8 even though local-tz date is May 9.
    assert "- 2026-05-08: datebound" in out
    assert "2026-05-09: datebound" not in out


def test_append_only_merge_orders_bullets_by_created_ascending(tmp_path: Path) -> None:
    later = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 18, 0, tzinfo=UTC))
    earlier = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    cand_later = ExtractCandidate(
        text="later",
        evidence=f"raw/{later.path.parent.name}/{later.path.name}",
    )
    cand_earlier = ExtractCandidate(
        text="earlier",
        evidence=f"raw/{earlier.path.parent.name}/{earlier.path.name}",
    )
    # Pass in reverse order; expect output sorted by created ascending.
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=[cand_later, cand_earlier],
        raw_lookup=_lookup([later, earlier]),
    )
    # Earlier bullet appears first.
    earlier_idx = out.index("earlier")
    later_idx = out.index("later")
    assert earlier_idx < later_idx


def test_append_only_merge_skips_empty_text_with_debug_log(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    # The candidate's text is "   " (whitespace), which normalises to "". The
    # producer is pure: it skips silently with a DEBUG log. We have to use a
    # dummy non-whitespace text for the model validation (min_length=1) and
    # then go around model validation -- or use a single-character whitespace
    # that the regex permits and the model accepts. ``Field(min_length=1)``
    # counts whitespace as length-1, so " " is acceptable to Pydantic but
    # normalises to "" at the producer.
    candidate = ExtractCandidate(
        text=" ",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    with caplog.at_level(logging.DEBUG, logger="remory.sleep.merge"):
        out = append_only_merge(
            section=_evidence_log_section(),
            current_text="existing\n",
            candidates=[candidate],
            raw_lookup=_lookup([raw]),
        )
    # No bullet was added; current_text preserved.
    assert out == "existing\n"
    # A debug log fired.
    assert any("skipping empty-text candidate" in rec.getMessage() for rec in caplog.records)


def test_append_only_merge_strips_multiline_text_to_single_line(tmp_path: Path) -> None:
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    candidate = ExtractCandidate(
        text="line one\nline two\r\nline three",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=[candidate],
        raw_lookup=_lookup([raw]),
    )
    # Output is a single bullet line; no newlines mid-bullet.
    bullet_line = out.rstrip("\n")
    assert "\n" not in bullet_line
    # Per D4.5: ``text.replace('\n', ' ').replace('\r', ' ').strip()``. Sequential
    # ``\r\n`` collapses to two spaces -- pinned by spec, not a bug to fix.
    assert "line one line two  line three" in bullet_line


def test_append_only_merge_strips_leading_date_prefix_from_model_supplied_text(
    tmp_path: Path,
) -> None:
    """Real bug: the extractor sometimes prefixes its own ``YYYY-MM-DD``
    to the text (e.g. ``"2026-05-17 — Shared CV..."``), and the harness
    prepends the entry's date too — so the rendered bullet ends up as
    ``"- 2026-05-17: 2026-05-17 — Shared CV..."``. The extract prompt
    now tells the model not to do this, but the merger strips a leading
    date defensively so output stays clean even if the model slips."""
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 17, 9, 30, tzinfo=UTC))
    rel = f"raw/{raw.path.parent.name}/{raw.path.name}"
    # Three common shapes the model has been observed to use.
    candidates = [
        ExtractCandidate(text="2026-05-17 — Shared CV today", evidence=rel),
        ExtractCandidate(text="2026-05-17: Specified gaps", evidence=rel),
        ExtractCandidate(text="2026-05-17 - Decided on Route 2", evidence=rel),
    ]
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=candidates,
        raw_lookup=_lookup([raw]),
    )
    # Each bullet renders with exactly one leading "2026-05-17:" (from
    # the harness), not the model's redundant prefix as well.
    assert "2026-05-17: Shared CV today" in out
    assert "2026-05-17: Specified gaps" in out
    assert "2026-05-17: Decided on Route 2" in out
    # No bullet contains the duplicated date.
    assert "2026-05-17: 2026-05-17" not in out


def test_append_only_merge_uses_posix_path_separators_on_all_platforms(
    tmp_path: Path,
) -> None:
    """The evidence string is POSIX by D9; pass-through must preserve forward slashes."""
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    candidate = ExtractCandidate(
        text="x",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=[candidate],
        raw_lookup=_lookup([raw]),
    )
    assert "raw/2026/2026-05-09-0930.md" in out
    assert "\\" not in out  # no backslashes anywhere


def test_append_only_merge_unknown_evidence_string_raises(tmp_path: Path) -> None:
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    candidate = ExtractCandidate(
        text="x",
        evidence="raw/2026/missing-file.md",
    )
    with pytest.raises(MergeError, match="unknown evidence"):
        append_only_merge(
            section=_evidence_log_section(),
            current_text="",
            candidates=[candidate],
            raw_lookup=_lookup([raw]),
        )


def test_append_only_merge_preserves_existing_body(tmp_path: Path) -> None:
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    candidate = ExtractCandidate(
        text="new bullet",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    existing = (
        "- 2026-04-01: prior insight (evidence: raw/2026/2026-04-01-1200.md)\n"
        "- 2026-04-15: another (evidence: raw/2026/2026-04-15-0900.md)\n"
    )
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text=existing,
        candidates=[candidate],
        raw_lookup=_lookup([raw]),
    )
    # All prior content survives.
    assert "2026-04-01: prior insight" in out
    assert "2026-04-15: another" in out
    # And the new bullet is present.
    assert "2026-05-09: new bullet" in out
    # The new bullet is at the bottom.
    assert out.index("prior insight") < out.index("new bullet")


def test_append_only_merge_byte_shape_matches_wire_format(tmp_path: Path) -> None:
    """Exact-bytes assertion against the D4 wire format."""
    raw = _make_pending_raw(tmp_path, datetime(2026, 5, 9, 9, 30, tzinfo=UTC))
    candidate = ExtractCandidate(
        text="exact",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=[candidate],
        raw_lookup=_lookup([raw]),
    )
    expected = "- 2026-05-09: exact (evidence: raw/2026/2026-05-09-0930.md)\n"
    assert out == expected


def test_append_only_merge_pure_no_io_no_backend(tmp_path: Path) -> None:
    """No backend reference accepted; the function signature is the proof.

    This is a structural check rather than a behaviour check: the function
    cannot accept a Backend because none is in its parameter list. We pin
    the parameter set so accidental future additions surface in review.
    """
    import inspect

    sig = inspect.signature(append_only_merge)
    assert set(sig.parameters) == {"section", "current_text", "candidates", "raw_lookup"}


def test_append_only_merge_zero_pads_single_digit_month_and_day(tmp_path: Path) -> None:
    raw = _make_pending_raw(tmp_path, datetime(2026, 1, 3, 9, 30, tzinfo=UTC))
    candidate = ExtractCandidate(
        text="x",
        evidence=f"raw/{raw.path.parent.name}/{raw.path.name}",
    )
    out = append_only_merge(
        section=_evidence_log_section(),
        current_text="",
        candidates=[candidate],
        raw_lookup=_lookup([raw]),
    )
    assert "- 2026-01-03:" in out
