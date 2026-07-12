# ADR 0013: Recording supersessions — the merger notes when new evidence overrides old, instead of silently overwriting

**Status:** Proposed (targets 0.3.0; not yet implemented).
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

## Decision (proposed)

1. **Keep recency-wins for asserted content.** `state.md` continues to
   reflect the current truth. A section is not turned into a ledger of
   contradictions.

2. **Record the supersession inline, in the same section, at merge
   time.** When the merger drops or corrects material because a
   candidate contradicts the current section text, it appends a dated,
   single-line note recording what changed.

3. **This respects section isolation and needs no new plumbing.** The
   merger already holds exactly the two things a within-section
   supersession note requires: the section's current text and the
   contradicting candidate. It writes the note using only that context.
   No other section enters the prompt; [ADR-0008](./0008-section-isolated-merges.md)
   is untouched. This is the reason inline-in-section wins over the
   append-only-log and route-to-critique alternatives, both of which
   need the merger (or orchestrator) to reach across sections.

4. **Format contract (proposed, to be pinned before implementation).**
   One line per supersession, a Markdown blockquote so it is visually an
   aside and mechanically greppable:

   ```
   > Updated 2026-07-12: previously you leaned toward autonomy; now you
   > lean toward a team-lead role.
   ```

   The leading `> Updated <ISO-date>:` marker is the contract. Explicit
   label over shape-based delimiter, ISO date, single logical line —
   the same serialization discipline the rest of the project follows so
   the note parses unambiguously under adversarial human content and can
   be recognised by a future `state.md` reader.

5. **Scope: all LLM-merged sections, every schema.** Not gated on a
   schema having an `evidence_log`. The note lives where the change
   happened.

6. **Bloat is the primary open risk, and the policy is: notes are
   ordinary section content.** A later merge that finds a supersession
   note stale or redundant may consolidate or drop it — the merger is
   told these notes may be summarised over time, exactly as any other
   prose in the section. Whether an additional age/count cap is needed
   is left to be validated during 0.3.0 dogfood rather than guessed here.

This is a prompt-plus-code change with snapshot tests, not a new user
knob — consistent with [ADR-0011](./0011-bundled-prompts.md). The
supersession behaviour is part of the bundled behavioural envelope.

## Consequences

- `state.md` becomes a record of not only what is currently true but
  *when and how the picture changed* — the on-brand answer to the bias
  this product is named against.
- The merge prompt gains a supersession instruction and the format
  marker, so `test_prompts_snapshot.py` goldens change. The change is
  visible in the diff in PR review, per ADR-0011.
- The `> Updated <date>:` marker is written to disk and re-read by
  future merges, so it is a wire-ish contract: pinning it is required,
  and any later change to the marker or date format needs a migration
  story, the same forward-compatibility discipline the project applies
  to on-disk enums.
- Costs: more merge tokens (the model must reason about supersession);
  accretion risk if the pruning policy proves too weak; and a
  false-supersession risk — the merger labelling a refinement as a
  reversal. Tone must stay warm (a supersession note reads as "you
  refined your thinking," never "you contradicted yourself").
- Explicitly unchanged: section isolation (ADR-0008), the
  backup/atomic-write path, and the recency-wins rule for asserted
  content. This ADR adds a note; it does not restructure the merge.

## Alternatives considered

- **Status quo — silent recency-wins.** Rejected: it makes the
  product's founding enemy the default behaviour of its core step, and
  it destroys the transition signal a second brain is most useful for.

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
  mechanism, kept as a possible extension. Only schemas that *have* such
  a section benefit, and the section-isolated merger cannot write to a
  different section — routing a supersession into the log requires
  orchestrator-level plumbing that reaches across sections, the very
  coupling ADR-0008 forbids the merger from having. If pursued, it is an
  orchestrator feature emitting a synthesised log candidate, and it
  deserves its own follow-up rather than riding this decision.

- **Stop preferring the new; keep both statements as co-equal.**
  Rejected. `state.md` would cease to assert a current position and
  decay into a pile of unresolved contradictions — the opposite of a
  distilled second brain. Both statements are already preserved in the
  raw/evidence layer; the consolidated view should still take a stance.

## References

- [ADR-0008](./0008-section-isolated-merges.md) — section isolation, the
  constraint the inline-note choice is designed to respect.
- [ADR-0011](./0011-bundled-prompts.md) — prompts are bundled; this is a
  prompt+code change with snapshot coverage, not a user knob.
- `docs/architecture.md` "Sleep pipeline stages" — extract/merge/critique
  and where the critic's cross-section pass sits.
- `src/remory/data_templates/.claude/agents/extractor.md` (rule 7) and
  `src/remory/sleep/prompts.py` (`MERGE_TEMPLATE`) — the current
  recency-wins instructions this ADR revises.
