"""Unit tests for ``remory.state``."""

from __future__ import annotations

import inspect
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

import remory.state as state_module
from remory.locking import topic_lock
from remory.schema import Schema, SchemaSection
from remory.state import (
    StateDoc,
    StateFrontmatter,
    StateParseError,
    StateSchemaMismatchError,
    StateSection,
    body_has_heading_line,
    is_supersession_note_line,
    prune_supersession_notes,
    read_state,
    render_state,
    validate_state,
    write_state,
)

pytestmark_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock only")


def _sample_doc() -> StateDoc:
    fm = StateFrontmatter(
        schema="job-profile",
        schema_version=1,
        last_consolidated=datetime(2026, 5, 7, 18, 20, tzinfo=UTC),
        entries_consolidated=12,
    )
    return StateDoc(
        frontmatter=fm,
        sections=[
            StateSection(title="Skills and strengths", body="Solid Python engineer.\n"),
            StateSection(title="Hard constraints", body="No relocation.\n"),
        ],
    )


# ---------------------------------------------------------------------------
# body_has_heading_line
# ---------------------------------------------------------------------------


def test_body_has_heading_line_prose_only_returns_false() -> None:
    assert body_has_heading_line("You are good at deep-focus work.\n") is False


def test_body_has_heading_line_mid_body_heading_returns_true() -> None:
    body = "You started favoring pairing.\n\n# What changed recently\nMore prose.\n"
    assert body_has_heading_line(body) is True


def test_body_has_heading_line_leading_heading_returns_true() -> None:
    assert body_has_heading_line("# Heading\n\nbody\n") is True


def test_body_has_heading_line_heading_inside_fenced_code_block_returns_false() -> None:
    body = "Here is a snippet:\n\n```python\n# not a heading\nx = 1\n```\n"
    assert body_has_heading_line(body) is False


def test_body_has_heading_line_bare_hash_without_trailing_space_returns_false() -> None:
    # The parser boundary requires ``"# "`` (trailing space); a bare ``"#"`` is body.
    assert body_has_heading_line("#\n") is False


def test_body_has_heading_line_hashtag_word_without_trailing_space_returns_false() -> None:
    assert body_has_heading_line("#tag is not a boundary\n") is False


# ---------------------------------------------------------------------------
# is_supersession_note_line
# ---------------------------------------------------------------------------


def test_is_supersession_note_line_matches_marker() -> None:
    line = "> Updated 2026-05-09: previously X; now Y. (evidence: raw/2026/x.md)\n"
    assert is_supersession_note_line(line) is True


def test_is_supersession_note_line_without_trailing_newline_matches() -> None:
    assert is_supersession_note_line("> Updated 2026-05-09: previously X; now Y.") is True


def test_is_supersession_note_line_plain_blockquote_is_not_a_note() -> None:
    # A ``>`` line that is not the ``> Updated <date>:`` marker is untouched.
    assert is_supersession_note_line("> just a quote\n") is False


def test_is_supersession_note_line_requires_iso_date() -> None:
    assert is_supersession_note_line("> Updated soon: something changed\n") is False


def test_is_supersession_note_line_prose_returns_false() -> None:
    assert is_supersession_note_line("You lean toward a team-lead role.\n") is False


# ---------------------------------------------------------------------------
# prune_supersession_notes
# ---------------------------------------------------------------------------


def _note(date: str, tag: str) -> str:
    return f"> Updated {date}: previously {tag}-old; now {tag}-new. (evidence: raw/2026/{tag}.md)\n"


def test_prune_supersession_notes_under_cap_returns_body_unchanged() -> None:
    body = (
        "You lean toward a team-lead role.\n\n"
        + _note("2026-05-09", "a")
        + _note("2026-05-10", "b")
    )
    new_body, dropped = prune_supersession_notes(body, keep=5)
    assert new_body == body
    assert dropped == 0


def test_prune_supersession_notes_over_cap_keeps_newest_dated_drops_older() -> None:
    # Four notes, ascending dates in document order; keep 2 -> the two newest.
    body = (
        "Prose.\n\n"
        + _note("2026-01-01", "a")
        + _note("2026-02-01", "b")
        + _note("2026-03-01", "c")
        + _note("2026-04-01", "d")
    )
    new_body, dropped = prune_supersession_notes(body, keep=2)
    assert dropped == 2
    # The two newest-dated notes survive; the two oldest are gone.
    assert "2026-03-01" in new_body
    assert "2026-04-01" in new_body
    assert "2026-01-01" not in new_body
    assert "2026-02-01" not in new_body
    # Prose is preserved.
    assert new_body.startswith("Prose.\n")


def test_prune_supersession_notes_selects_by_date_not_document_position() -> None:
    """Notes are stored OUT of date order (an LLM merge may reorder them). The
    pruner keeps the newest DATES, not the last document positions -- and leaves
    the kept notes in their original document order (revision #4)."""
    body = (
        _note("2026-04-01", "d")  # newest date, but FIRST in the document
        + _note("2026-01-01", "a")
        + _note("2026-03-01", "c")
        + _note("2026-02-01", "b")  # oldest-but-one date, LAST in the document
    )
    new_body, dropped = prune_supersession_notes(body, keep=2)
    assert dropped == 2
    # Kept: the two newest DATES (2026-04-01, 2026-03-01), regardless of where
    # they sit in the document.
    assert "2026-04-01" in new_body
    assert "2026-03-01" in new_body
    assert "2026-01-01" not in new_body
    assert "2026-02-01" not in new_body
    # Kept notes stay in their ORIGINAL document order: 04-01 preceded 03-01.
    assert new_body.index("2026-04-01") < new_body.index("2026-03-01")


def test_prune_supersession_notes_ignores_fenced_note_lines() -> None:
    """A ``> Updated`` line inside a code fence is body, not a note, and is
    never counted or dropped."""
    fenced = "```\n> Updated 2026-01-01: fenced example. (evidence: raw/2026/z.md)\n```\n"
    body = (
        "Prose.\n\n"
        + fenced
        + _note("2026-02-01", "b")
        + _note("2026-03-01", "c")
        + _note("2026-04-01", "d")
    )
    new_body, dropped = prune_supersession_notes(body, keep=2)
    # Only the three UNFENCED notes count; keep 2 -> drop 1 (the oldest, 02-01).
    assert dropped == 1
    assert "2026-02-01: previously" not in new_body
    # The fenced example survives untouched.
    assert "> Updated 2026-01-01: fenced example." in new_body


def test_prune_supersession_notes_leaves_non_note_blockquotes_untouched() -> None:
    body = (
        "> a plain quote the user wrote\n"
        + _note("2026-01-01", "a")
        + _note("2026-02-01", "b")
        + _note("2026-03-01", "c")
    )
    new_body, dropped = prune_supersession_notes(body, keep=1)
    assert dropped == 2
    # The plain (non-marker) blockquote is never a note -> preserved.
    assert "> a plain quote the user wrote" in new_body
    # Only the newest-dated note survives.
    assert "2026-03-01" in new_body
    assert "2026-01-01" not in new_body


def test_prune_supersession_notes_round_trips_through_render_read(tmp_path: Path) -> None:
    """A pruned body composes into a canonical, re-parseable ``state.md``."""
    body = (
        "You lean toward a team-lead role.\n\n"
        + _note("2026-01-01", "a")
        + _note("2026-02-01", "b")
        + _note("2026-03-01", "c")
    )
    new_body, _ = prune_supersession_notes(body, keep=1)
    doc = StateDoc(
        frontmatter=StateFrontmatter(schema="job-profile", schema_version=1),
        sections=[StateSection(title="Current leaning", body=new_body)],
    )
    p = tmp_path / "state.md"
    p.write_text(render_state(doc), encoding="utf-8")
    parsed = read_state(p)
    assert parsed.sections[0].body.rstrip("\n") == new_body.rstrip("\n")


def test_render_state_then_read_state_byte_stable_on_canonical_input(tmp_path: Path) -> None:
    doc = _sample_doc()
    rendered = render_state(doc)
    p = tmp_path / "state.md"
    p.write_text(rendered, encoding="utf-8")
    parsed = read_state(p)
    re_rendered = render_state(parsed)
    assert re_rendered == rendered


def test_render_read_idempotent_after_one_normalisation_pass_on_handcrafted_input(
    tmp_path: Path,
) -> None:
    """One normalisation pass converges even on handcrafted, unusual input."""
    handcrafted = (
        "---\n"
        # Different key order, single-quoted strings, hand-typed datetime.
        "entries_consolidated: 3\n"
        "schema_version: 1\n"
        "schema: 'job-profile'\n"
        "last_consolidated: '2026-05-07T18:20:00Z'\n"
        "---\n"
        "\n"
        "# Skills and strengths\n"
        "\n"
        "Some prose.\n"
        "\n"
        "# Hard constraints\n"
        "\n"
        "No relocation.\n"
    )
    p = tmp_path / "state.md"
    p.write_text(handcrafted, encoding="utf-8")
    once = render_state(read_state(p))
    p2 = tmp_path / "state2.md"
    p2.write_text(once, encoding="utf-8")
    twice = render_state(read_state(p2))
    assert once == twice


def test_heading_inside_fenced_code_block_is_body_not_section(tmp_path: Path) -> None:
    doc_text = (
        "---\n"
        "schema: job-profile\n"
        "schema_version: 1\n"
        "entries_consolidated: 0\n"
        "---\n"
        "\n"
        "# Section A\n"
        "\n"
        "Some prose.\n"
        "\n"
        "```\n"
        "# Not a heading\n"
        "```\n"
        "\n"
        "Trailing prose still in section A.\n"
    )
    p = tmp_path / "state.md"
    p.write_text(doc_text, encoding="utf-8")
    doc = read_state(p)
    assert [s.title for s in doc.sections] == ["Section A"]
    body = doc.sections[0].body
    assert "# Not a heading" in body
    assert "Trailing prose still in section A." in body


def test_section_ordering_preserved_round_trip(tmp_path: Path) -> None:
    doc = StateDoc(
        frontmatter=StateFrontmatter(schema="job-profile", schema_version=1),
        sections=[
            StateSection(title="Beta", body="b\n"),
            StateSection(title="Alpha", body="a\n"),
            StateSection(title="Gamma", body="g\n"),
        ],
    )
    p = tmp_path / "state.md"
    p.write_text(render_state(doc), encoding="utf-8")
    parsed = read_state(p)
    assert [s.title for s in parsed.sections] == ["Beta", "Alpha", "Gamma"]


def test_body_verbatim_per_section_with_unusual_whitespace(tmp_path: Path) -> None:
    body = "  indented line\n\n\nblank lines above\n\t\ttabbed\n"
    doc = StateDoc(
        frontmatter=StateFrontmatter(schema="job-profile", schema_version=1),
        sections=[StateSection(title="A", body=body)],
    )
    p = tmp_path / "state.md"
    p.write_text(render_state(doc), encoding="utf-8")
    parsed = read_state(p)
    # Body normalisation strips trailing newlines down to one. Internal
    # whitespace is verbatim; the trailing run collapses to a single ``\n``.
    assert parsed.sections[0].body.rstrip("\n") == body.rstrip("\n")
    assert "  indented line" in parsed.sections[0].body
    assert "\t\ttabbed" in parsed.sections[0].body


def test_preamble_before_first_heading_raises_StateParseError(tmp_path: Path) -> None:
    doc_text = (
        "---\n"
        "schema: job-profile\n"
        "schema_version: 1\n"
        "---\n"
        "\n"
        "Stray prose before any heading.\n"
        "\n"
        "# A heading\n"
        "\n"
        "body\n"
    )
    p = tmp_path / "state.md"
    p.write_text(doc_text, encoding="utf-8")
    with pytest.raises(StateParseError):
        read_state(p)


def test_missing_closing_frontmatter_fence_raises_StateParseError(tmp_path: Path) -> None:
    doc_text = "---\nschema: job-profile\nschema_version: 1\n# Body\n\nno closing fence above\n"
    p = tmp_path / "state.md"
    p.write_text(doc_text, encoding="utf-8")
    with pytest.raises(StateParseError):
        read_state(p)


@pytestmark_posix
def test_write_state_without_lock_raises_assertion_programming_bug(tmp_path: Path) -> None:
    """Programming-bug check: catches the caller forgetting to acquire the topic
    lock at all. NOT a defence against concurrent release between the assertion
    and the atomic rename. Phase 3 may revisit lock/write coupling.
    """
    d = tmp_path / "topic"
    d.mkdir()
    doc = _sample_doc()
    with pytest.raises(AssertionError, match="write_state requires the topic lock"):
        write_state(d / "state.md", doc)


@pytestmark_posix
def test_write_state_under_lock_round_trip(tmp_path: Path) -> None:
    d = tmp_path / "topic"
    d.mkdir()
    doc = _sample_doc()
    with topic_lock(d):
        write_state(d / "state.md", doc)
    parsed = read_state(d / "state.md")
    assert parsed.frontmatter == doc.frontmatter
    assert [s.title for s in parsed.sections] == [s.title for s in doc.sections]


def test_validate_state_matches_schema_titles_in_order_or_raises_StateSchemaMismatchError() -> None:
    schema = Schema(
        name="custom",
        version=1,
        description="d",
        persona="p",
        sections=[
            SchemaSection(id="alpha", title="Alpha", description="a"),
            SchemaSection(id="beta", title="Beta", description="b"),
        ],
    )
    good = StateDoc(
        frontmatter=StateFrontmatter(schema="custom", schema_version=1),
        sections=[
            StateSection(title="Alpha", body="\n"),
            StateSection(title="Beta", body="\n"),
        ],
    )
    validate_state(good, schema)  # no raise

    swapped = StateDoc(
        frontmatter=StateFrontmatter(schema="custom", schema_version=1),
        sections=[
            StateSection(title="Beta", body="\n"),
            StateSection(title="Alpha", body="\n"),
        ],
    )
    with pytest.raises(StateSchemaMismatchError):
        validate_state(swapped, schema)


# ---------------------------------------------------------------------------
# Architectural-rule tests
# ---------------------------------------------------------------------------


def test_state_module_exports_no_update_section() -> None:
    """state.py is whole-document only; no public ``update_section``."""
    assert not hasattr(state_module, "update_section")


def test_validate_state_signature_takes_schema() -> None:
    sig = inspect.signature(validate_state)
    assert list(sig.parameters) == ["doc", "schema"]
