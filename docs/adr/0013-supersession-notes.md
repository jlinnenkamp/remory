# ADR 0013: Recording supersessions — the merger notes when new evidence overrides old, instead of silently overwriting

**Status:** Accepted (design). Implementation targets 0.3.0.
**Date:** 2026-07-12.

## Context

Remory exists to refuse recency bias: the failure mode where a memory
system, pulled by the most recent input, bleaches out older context
until its picture of the user drifts toward whatever they said this
week. [ADR-0008](./0008-section-isolated-merges.md) is the structural
defence — one LLM call per section, so the model cannot drift *between*
sections. This ADR is about a different leak of the same bias: drift
*within* a section, over time, when new evidence contradicts old.

The contradiction path today spans two stages:

- The **extractor** deliberately surfaces both sides. Its rule 7
  (`extractor.md`): *"If a raw entry contradicts an earlier one, both go
  in. The merger resolves it."*
- The **merger** resolves it by overwriting. The bundled merge prompt
  (`sleep/prompts.py`, `MERGE_TEMPLATE`): *"Keep existing material that
  remains accurate. Drop or correct material that the new evidence
  contradicts."*

That resolution rule is **recency-wins, and silent**. When this week's
statement contradicts last month's, the merger rewrites the section to
the new position and the old one simply disappears from `state.md` — no
date, no note, no "you changed your mind."

The only contradiction surface that exists today is the **critic**
(stage 3), and it does not cover this case. The critic is optional (it
runs only for `merge_and_critique` schemas — `job-profile`, `coaching`;
`workout` has none), it compares *across* sections rather than *within*
one over time, it is advisory (it writes `_review.md`, never `state.md`),
and — decisively — it is blind here: the merger has already dropped the
old material by the time the critic reads the new `state.md`, so the
superseded fact is not in the critic's input either.

The net effect: the **transition** — arguably the single most valuable
signal for a second brain — is erased from every surface the user reads
(`state.md` and `_review.md`). It survives only in the raw entry on
disk, which the user would have to diff by hand to notice their own
belief moved.

Two things are worth separating. Recency-wins for the *asserted content*
is correct: `state.md` should present a distilled current picture, not a
transcript of every position the user ever held. The bug is not the
resolution rule. The bug is that the resolution is **silent**. The fix
is to record the delta, not to stop preferring the new.

## Decision

1. **Keep recency-wins for asserted content.** `state.md` continues to
   reflect the current truth. A section is not turned into a ledger of
   contradictions.

2. **Record the supersession inline, in the same section, at merge
   time.** When the merger drops or corrects material because a
   candidate contradicts the current section text, it appends a dated,
   single-line note recording what changed.

3. **This respects section isolation and needs no cross-section
   plumbing.** The merger already holds exactly the two things a
   within-section supersession note requires: the section's current text
   and the contradicting candidate. It writes the note using only that
   context. No other section enters the prompt;
   [ADR-0008](./0008-section-isolated-merges.md) is untouched. This is
   the reason inline-in-section wins over the append-only-log and
   route-to-critique alternatives, both of which need the merger (or
   orchestrator) to reach across sections.

4. **Format contract — a real wire contract, pinned before
   implementation.** One line per supersession, a Markdown blockquote so
   it is visually an aside and mechanically greppable, carrying the
   evidence path the way append-only bullets already do:

   ```
   > Updated 2026-05-09: previously you leaned toward autonomy; now you
   > lean toward a team-lead role. (evidence: raw/2026/2026-05-09-0930.md)
   ```

   The leading `> Updated <ISO-date>:` marker is a **real contract** a
   future `state.md` reader may parse — not merely an emission style.
   Explicit label over shape-based delimiter, ISO date, single logical
   line: the serialization discipline the rest of the project follows so
   the note parses unambiguously under adversarial human content.

   **The date is the evidence date, not the sleep-run date.** They can
   differ by weeks when a user lets entries pile up, and the
   user-meaningful one is when the change actually happened. This
   requires plumbing the created timestamp of the superseding
   candidate's raw entry into the merge prompt — which today renders
   candidates with no date at all (`MERGE_TEMPLATE` interpolates only
   `candidate.text` and `candidate.evidence`). `append_only_merge`
   already resolves `evidence -> RawEntry.frontmatter.created` via the
   raw lookup; the merge path must do the same and render the date (and
   path) into the merger's context, or the model will hallucinate a date
   it cannot know.

5. **Scope: opt-out per section via a schema flag, default on.** A new
   per-section `supersession_notes: bool` (default `true`) in the schema
   YAML. Rolling-log sections — `workout.recent_sessions`, whose stated
   semantics are churn where "older entries roll off" — set it `false`;
   there, a superseding entry is the *designed* behaviour, not signal,
   and notes would be day-one spam ("previously you did squats Tuesday;
   now you did deadlifts Thursday"). This is a schema-author knob, not a
   user-editable prompt override, so it is consistent with
   [ADR-0010](./0010-yaml-schemas-only.md) and does not conflict with the
   no-user-prompt-overrides rule in [ADR-0011](./0011-bundled-prompts.md).

6. **Pruning is mechanical, not model judgment.** Because the marker is a
   real contract (point 4), notes must stay parseable — so they are NOT
   left for a later merge to rewrite or drop as ordinary prose, which
   would make the contract unenforceable. Instead the harness prunes them
   age- or count-capped: the same mechanical-retention discipline
   [ADR-0005](./0005-claude-template-backups-retention.md) applies to
   backups, where a writer (not a model) decides when an old artefact
   ages out. The exact cap (N most-recent per section, or an age horizon)
   is a 0.3.0 tuning question; that it is mechanical is not.

7. **The revise pass must be taught to preserve notes.**
   `MERGE_REVISE_TEMPLATE` currently instructs the model to remove
   "redundancy with the original section text." A freshly written
   supersession note is semi-redundant with the section's history by
   construction, so the revise pass (stage 2's generate-then-revise
   sub-pass on `merge_and_critique` topics) is exactly the thing that
   would eat notes moments after the draft writes them. The 0.3.0 change
   must update the revise template too ("supersession notes are not
   redundancy; preserve them"); the snapshot tests will force this to be
   explicit.

This is a prompt-plus-code change with snapshot tests, not a new user
knob — consistent with [ADR-0011](./0011-bundled-prompts.md). The
supersession behaviour is part of the bundled behavioural envelope.

## Consequences

- `state.md` becomes a record of not only what is currently true but
  *when and how the picture changed* — the on-brand answer to the bias
  this product is named against.
- The merge prompt gains a supersession instruction and the format
  marker, the revise prompt gains a preserve-notes instruction, and the
  candidate rendering gains a date; so `test_prompts_snapshot.py` goldens
  change. The change is visible in the diff in PR review, per ADR-0011.
- The `> Updated <date>:` marker is written to disk and re-read by future
  readers, so it is a wire contract: pinning it is required, and any
  later change to the marker or date format needs a migration story, the
  same forward-compatibility discipline the project applies to on-disk
  enums. The mechanical pruning of point 6 is what keeps that contract
  enforceable over time.
- **This is a prompted, best-effort behaviour — not a structural
  invariant like [ADR-0008](./0008-section-isolated-merges.md).** "This
  candidate contradicts that sentence" is an LLM judgment with no
  mechanical oracle. The failure modes are false supersessions (a
  refinement labelled a reversal) and missed ones (a real reversal not
  noted); a missed supersession degrades silently to the status-quo
  overwrite with no way to measure it. That degradation is graceful and
  acceptable, but the project's credibility rests on being precise about
  which guarantees are structural and which are prompted. This one is
  prompted. The tone must stay warm — a note reads as "you refined your
  thinking," never "you contradicted yourself."
- Costs: more merge tokens (the model must reason about supersession),
  plus the mechanical-pruning bookkeeping. Explicitly unchanged: section
  isolation (ADR-0008), the backup/atomic-write path, and the
  recency-wins rule for asserted content. This ADR adds a note and a
  pruning policy; it does not restructure the merge.

## Alternatives considered

- **Status quo — silent recency-wins.** Rejected: it makes the product's
  founding enemy the default behaviour of its core step, and it destroys
  the transition signal a second brain is most useful for.

- **Notes as best-effort prose, no persistence contract.** A lighter
  variant of the decision: the `> Updated` marker governs only how notes
  are *written*, and a later merge may consolidate or drop a note as
  ordinary prose. Rejected because it is internally inconsistent — if any
  future merge can delete a note, no future reader can rely on notes
  being present, so the "contract" degrades to a style guide and the
  transition signal is once again at the model's mercy. Choosing a real
  contract (point 4) forces the mechanical-pruning policy (point 6); the
  two stand or fall together.

- **Route contradictions to the critique (`_review.md`).** Rejected as
  the primary mechanism. The critique is optional (no `workout`),
  advisory, post-hoc, and — the fatal flaw — blind to within-section
  supersessions, because the merger drops the old material before the
  critic reads the new state. Making it work would require forwarding
  every superseded fragment into the critic's context, more plumbing for
  a channel the user can ignore. It remains viable as a *complement* for
  the cross-section contradictions the critic already handles, but it
  does not solve this finding.

- **Append the supersession to an append-only log
  (e.g. `evidence_log`) instead of inline.** Rejected as the primary
  mechanism. Only schemas that *have* such a section benefit, and the
  section-isolated merger cannot write to a different section — routing a
  supersession into the log requires orchestrator-level plumbing that
  reaches across sections, the very coupling ADR-0008 forbids the merger
  from having. If pursued later, it is an orchestrator feature emitting a
  synthesised log candidate, and it deserves its own follow-up rather
  than riding this decision.

- **Stop preferring the new; keep both statements as co-equal.**
  Rejected. `state.md` would cease to assert a current position and decay
  into a pile of unresolved contradictions — the opposite of a distilled
  second brain. Both statements are already preserved in the
  raw/evidence layer; the consolidated view should still take a stance.

## References

- [ADR-0005](./0005-claude-template-backups-retention.md) — mechanical,
  capped retention decided by a writer not a model; the model for the
  note-pruning policy (point 6).
- [ADR-0008](./0008-section-isolated-merges.md) — section isolation, the
  structural invariant the inline-note choice is designed to respect, and
  the contrast for "structural vs prompted" guarantees.
- [ADR-0010](./0010-yaml-schemas-only.md) — declarative YAML schemas; the
  per-section `supersession_notes` opt-out (point 5) is a schema-author
  knob under this policy.
- [ADR-0011](./0011-bundled-prompts.md) — prompts are bundled; this is a
  prompt+code change with snapshot coverage, not a user knob.
- `docs/architecture.md` "Sleep pipeline stages" — extract/merge/critique
  and where the critic's cross-section pass sits.
- `src/remory/data_templates/.claude/agents/extractor.md` (rule 7),
  `src/remory/sleep/prompts.py` (`MERGE_TEMPLATE`, `MERGE_REVISE_TEMPLATE`),
  and `src/remory/sleep/merge.py` (`append_only_merge`'s date/evidence
  resolution) — the current instructions and the plumbing this ADR revises.
