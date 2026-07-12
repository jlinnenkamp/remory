"""Stage 2 of the sleep pipeline: per-section merge.

Two paths:

* :func:`merge_section` -- LLM-driven merge of a non-append-only section.
  Section isolation is enforced at the prompt layer (one
  :class:`~remory.sleep.prompts.MergeContext` -> one section).
* :func:`append_only_merge` -- pure mechanical append for ``append_only``
  sections, no LLM call. Implements the wire format from D4.

Schema-drift detection lives in the orchestrator, not here. The
orchestrator walks BOTH the OLD ``state.md`` sections AND the schema
sections; iterating only the schema would silently drop user-authored
content whose title is not in the schema. Nothing the user wrote
disappears silently -- drift sections are preserved verbatim at the
end of the rewritten ``state.md`` and surfaced via WARNING log,
``SleepResult.notes`` entries, and ``SUCCESS_WITH_WARNINGS`` status.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from remory.backends.base import (
    Backend,
    BackendInvocationError,
    BackendTimeoutError,
)
from remory.raw import RawEntry
from remory.schema import SchemaSection
from remory.sleep.extract import ExtractCandidate
from remory.sleep.prompts import (
    MergeCandidateView,
    MergeContext,
    render_merge_prompt,
    render_merge_revise_prompt,
)
from remory.state import body_has_heading_line
from remory.topic import Knobs

__all__ = [
    "MergeError",
    "append_only_merge",
    "merge_section",
]


_log = logging.getLogger("remory.sleep.merge")


def _evidence_date_iso(created: datetime) -> str:
    """Resolve a raw entry's ``created`` timestamp to a ``YYYY-MM-DD`` string.

    UTC-normalised when tz-aware; naive datetimes are formatted as-is (never
    silently shifted by local-clock skew). Shared by :func:`append_only_merge`
    (the ``append_only`` bullet date) and :func:`merge_section` (the
    supersession-note date in :class:`MergeCandidateView`) so both stamp the
    evidence date via one chain -- the invariant ADR-0013 relies on.
    """
    if created.tzinfo is None:
        return created.strftime("%Y-%m-%d")
    return created.astimezone(UTC).strftime("%Y-%m-%d")


class MergeError(Exception):
    """Raised when merge fails irrecoverably.

    Includes precondition violations (e.g. ``section.append_only is True``,
    no candidates), backend errors after retries are exhausted, and
    :func:`append_only_merge`'s "unknown evidence string" case.
    """


# ---------------------------------------------------------------------------
# LLM-driven merge
# ---------------------------------------------------------------------------


def _invoke_with_retries(backend: Backend, *, prompt: str, cwd: Path | None) -> str:
    retrying = Retrying(
        retry=retry_if_exception_type((BackendTimeoutError, BackendInvocationError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=8.0),
        reraise=True,
    )
    for attempt in retrying:
        with attempt:
            result = backend.headless(prompt=prompt, agent="merger", cwd=cwd, json_output=False)
            return result.text
    raise RuntimeError("unreachable: tenacity Retrying exited loop without returning or raising")


def _degenerate_reason(text: str) -> str | None:
    """Return a short reason if merge output is degenerate, else None.

    Degeneracy is defined narrowly (no length heuristics, no refusal/apology
    string-matching):

    * empty or whitespace-only output, or
    * output that contains a Markdown heading line anywhere in the body.

    The heading rule mirrors :func:`remory.state.body_has_heading_line`, which
    is the exact section-boundary invariant the ``state.md`` parser imposes: an
    unfenced line starting with ``"# "`` is read as a new section boundary.
    Checking every line (fence-aware), not just the first, prevents a mid-body
    heading from being written and then re-split into a phantom section --
    silent data loss -- on the next :func:`~remory.state.read_state`. A bare
    ``"#"`` or ``"#foo"`` line is body, not a boundary, so it is not flagged.
    The merge prompt forbids emitting any heading (the caller renders it).
    """
    if not text.strip():
        return "empty or whitespace-only"
    if body_has_heading_line(text):
        return "contains a Markdown heading line"
    return None


def _invoke_validated(
    backend: Backend,
    *,
    build_prompt: Callable[[bool], str],
    section: SchemaSection,
    cwd: Path | None,
) -> str:
    """Invoke the merger and enforce the two-tier anti-degeneracy policy.

    ``build_prompt`` renders the prompt for a given ``stricter`` flag. The
    first attempt uses ``stricter=False``; if the output is degenerate we
    WARNING-log and retry once with ``stricter=True``. If the retry is still
    degenerate, :class:`MergeError` is raised (the orchestrator maps this to
    a clean abort -- no partial write).
    """
    text = _invoke_with_retries(backend, prompt=build_prompt(False), cwd=cwd)
    reason = _degenerate_reason(text)
    if reason is None:
        return text
    _log.warning(
        "merge: degenerate output; retrying with stricter prompt",
        extra={"section_id": section.id, "stage": "merge", "reason": reason},
    )
    text = _invoke_with_retries(backend, prompt=build_prompt(True), cwd=cwd)
    reason = _degenerate_reason(text)
    if reason is None:
        return text
    raise MergeError(f"merger returned degenerate output after stricter retry: {reason}")


def _build_candidate_views(
    candidates: Sequence[ExtractCandidate],
    raw_lookup: Mapping[str, RawEntry],
    section: SchemaSection,
) -> tuple[MergeCandidateView, ...]:
    """Resolve each candidate's evidence date into a :class:`MergeCandidateView`.

    Uses the SAME ``raw_lookup`` chain as :func:`append_only_merge`: an
    evidence path with no matching entry raises :class:`MergeError` (ADR-0013,
    review revision #5). This resolves BEFORE the prompt is rendered, so a
    hallucinated-but-regex-valid citation aborts the sleep cleanly instead of
    silently entering ``state.md``.
    """
    views: list[MergeCandidateView] = []
    for candidate in candidates:
        entry = raw_lookup.get(candidate.evidence)
        if entry is None:
            raise MergeError(
                f"merge_section: unknown evidence {candidate.evidence!r} in section "
                f"{section.id!r}; not in raw_lookup"
            )
        views.append(
            MergeCandidateView(
                text=candidate.text,
                evidence=candidate.evidence,
                date_iso=_evidence_date_iso(entry.frontmatter.created),
            )
        )
    return tuple(views)


def merge_section(
    *,
    backend: Backend,
    section: SchemaSection,
    current_text: str,
    candidates: Sequence[ExtractCandidate],
    raw_lookup: Mapping[str, RawEntry],
    persona: str,
    knobs: Knobs,
    revise: bool,
    cwd: Path | None = None,
) -> str:
    """Run stage 2 for a single non-append-only section.

    Preconditions:
        * ``section.append_only is False``.
        * ``candidates`` is non-empty.
        * every ``candidate.evidence`` resolves in ``raw_lookup`` (else
          :class:`MergeError`, mirroring :func:`append_only_merge`).

    On ``revise=True`` a second backend call is made with the
    generate-then-revise prompt; the second output replaces the first. The
    draft is validated (see below) before it is fed into the revise prompt.

    Backend errors during merge bubble up as :class:`BackendInvocationError`
    or :class:`BackendOutputError`; the orchestrator translates them into a
    :class:`SleepError` with ``stage="merge"``.

    Anti-degeneracy policy (two-tier, mirrors extract):
        Each backend call's output is checked by :func:`_degenerate_reason`.
        Output that is empty/whitespace-only, or that contains a Markdown
        heading line anywhere (the ``state.md`` section-boundary rule), is
        degenerate -- the merge prompt forbids the heading, so a bare section
        body is required. On degeneracy we retry
        ONCE with a stricter prompt. If the output is still degenerate,
        :class:`MergeError` is raised. The orchestrator maps this to a clean
        abort: ``state.md`` is untouched, the raw entries stay PENDING, and
        the pre-sleep ``.bak`` remains -- nothing is written partially. This
        applies independently to the draft call and (when ``revise=True``)
        the revise call.
    """
    if section.append_only:
        raise MergeError(
            f"merge_section precondition violated: section {section.id!r} is append_only"
        )
    if not candidates:
        raise MergeError(
            f"merge_section precondition violated: no candidates for section {section.id!r}"
        )

    ctx = MergeContext(
        section=section,
        current_section_text=current_text,
        candidates=_build_candidate_views(candidates, raw_lookup, section),
        persona=persona,
        knobs=knobs,
    )

    def build_draft_prompt(stricter: bool) -> str:
        return render_merge_prompt(ctx, stricter=stricter)

    draft = _invoke_validated(backend, build_prompt=build_draft_prompt, section=section, cwd=cwd)
    if not revise:
        return draft

    def build_revise_prompt(stricter: bool) -> str:
        return render_merge_revise_prompt(ctx, draft=draft, stricter=stricter)

    return _invoke_validated(backend, build_prompt=build_revise_prompt, section=section, cwd=cwd)


# ---------------------------------------------------------------------------
# Append-only mechanical merge
# ---------------------------------------------------------------------------


# Strip a leading YYYY-MM-DD followed by a separator. The separator
# alternation covers ASCII hyphen, ASCII colon, em-dash (U+2014), and
# en-dash (U+2013); the model has been observed to use any of them.
# Em-dash and en-dash are spelled as unicode escapes so the source
# stays ASCII (avoids ruff RUF001 on ambiguous unicode characters).
_LEADING_DATE_RE = re.compile(
    "^\\d{4}-\\d{2}-\\d{2}\\s*[:\\-\u2014\u2013]\\s*",
)


def _normalise_text(text: str) -> str:
    """Multi-line -> single-line per D4.5, then strip a leading date prefix.

    Order pinned by spec: ``text.replace('\\n', ' ').replace('\\r', ' ').strip()``.
    Sequential ``\\r\\n`` collapses to two spaces; that is the wire contract.

    Defense in depth: if the extractor included its own ``YYYY-MM-DD``
    prefix in the text (e.g. ``"2026-05-17 — Shared CV..."``), strip it
    here. The harness prepends the entry's creation date via
    :func:`_format_bullet`, so a model-supplied date prefix shows up as
    a duplicate (``"- 2026-05-17: 2026-05-17 — Shared CV..."``). The
    extract prompt also tells the model not to include dates, but this
    guard fires regardless so output stays clean if the model slips.
    """
    single_line = text.replace("\n", " ").replace("\r", " ").strip()
    return _LEADING_DATE_RE.sub("", single_line, count=1)


def _format_bullet(date_iso: str, text: str, evidence: str) -> str:
    """Wire format from D4: ``- YYYY-MM-DD: {text} (evidence: {path})``."""
    return f"- {date_iso}: {text} (evidence: {evidence})"


def append_only_merge(
    *,
    section: SchemaSection,
    current_text: str,
    candidates: Sequence[ExtractCandidate],
    raw_lookup: Mapping[str, RawEntry],
) -> str:
    """Mechanical append for an ``append_only`` section.

    Pure: no I/O, no LLM. Implements the wire format pinned by D4:

    1. Date is zero-padded ``YYYY-MM-DD`` derived from
       ``RawEntry.frontmatter.created`` converted to UTC.
    2. ``{path}`` uses POSIX forward slashes (the input ``evidence`` string
       already conforms via D9 regex; pass-through).
    3. Bullets are ordered by ``frontmatter.created`` ascending when multiple
       candidates land in this section in one run.
    4. Empty ``{text}`` after normalisation is skipped silently with a debug
       log (extract-side bug; producer stays pure).
    5. Multi-line text is collapsed to a single line at the producer.

    ``raw_lookup`` maps the evidence string (e.g. ``raw/2026/2026-05-09-0930.md``)
    to its :class:`RawEntry`. An evidence string with no matching entry
    raises :class:`MergeError`.

    The ``current_text`` is preserved verbatim above the new bullets; if it
    is non-empty it is followed by a blank-line separator before the new
    bullets so the section stays valid markdown.
    """
    # Resolve every candidate to its RawEntry first, so an unknown evidence
    # raises before we start emitting bullets.
    enriched: list[tuple[ExtractCandidate, RawEntry]] = []
    for candidate in candidates:
        entry = raw_lookup.get(candidate.evidence)
        if entry is None:
            raise MergeError(
                f"append_only_merge: unknown evidence {candidate.evidence!r} in section "
                f"{section.id!r}; not in raw_lookup"
            )
        enriched.append((candidate, entry))

    # Sort by created ascending (D4.3).
    enriched.sort(key=lambda pair: pair[1].frontmatter.created)

    bullets: list[str] = []
    for candidate, entry in enriched:
        text_normalised = _normalise_text(candidate.text)
        if not text_normalised:
            _log.debug(
                "append_only_merge: skipping empty-text candidate",
                extra={
                    "section_id": section.id,
                    "evidence": candidate.evidence,
                },
            )
            continue
        # D4.1: zero-padded UTC date from RawEntry.frontmatter.created.
        # Naive datetimes are formatted as-is (never silently shifted by
        # local-clock skew). Shared with merge_section via _evidence_date_iso.
        date_iso = _evidence_date_iso(entry.frontmatter.created)
        bullets.append(_format_bullet(date_iso, text_normalised, candidate.evidence))

    if not bullets:
        # No bullets to add (every candidate had empty text). Preserve current
        # text verbatim.
        return current_text

    # Compose: existing body (verbatim) + blank-line separator + new bullets +
    # trailing newline. If existing body already ends with a newline, we still
    # want a blank line before the bullets, so we ensure exactly one ``\n``
    # between content and the leading ``-``.
    new_block = "\n".join(bullets) + "\n"
    if current_text == "":
        return new_block
    if current_text.endswith("\n\n"):
        # Already has the blank-line separator.
        return current_text + new_block
    if current_text.endswith("\n"):
        return current_text + "\n" + new_block
    return current_text + "\n\n" + new_block
