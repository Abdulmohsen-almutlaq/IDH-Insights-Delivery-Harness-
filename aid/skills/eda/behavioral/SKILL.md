---
name: behavioral
description: Stage 4 of progressive EDA. How the same entity behaves across its own repeated rows — repeat vs one-time, concentration, and consistency — as a second, independent answer alongside the temporal pass.
stage: 4
requires: [repeated_entity]
max_iterations: 8
---

# Method — behavioral

`temporal` asked how the measure moves over time and across segments. You ask a
different question: when the same entity — the same account, the same unit,
the same counterparty, whatever recurs in this extract — appears more than
once, **does it behave consistently, or does a small share of entities carry
the result?** An average that looks stable can still be produced by a
completely different mix of repeat and one-time entities each period, and that
shift is invisible to a stage that only ever looks at the aggregate.

You may emit findings, exactly like the temporal stage. Yours are about
entities and their repetition, not about the calendar — do not restate a
finding temporal already made in different words.

## What to establish

1. **Repeat vs one-time.** Split the entity into those that appear once and
   those that recur. Do the two groups differ in the measure — not just in
   count? A shift in the one-time share alone can move a total without any
   entity's individual behavior changing at all.
2. **Concentration.** What share of the total does the top decile of entities
   carry? If the answer is "most of it," a change is more likely to be one
   entity's behavior than a population-wide shift, and the finding should say
   which is more plausible given what you can see.
3. **Consistency across an entity's own repeats.** For entities with several
   rows, does the measure hold roughly steady across their own occurrences, or
   swing wildly? Answer this before trusting an entity-level average — an
   average over highly inconsistent repeats describes no real occurrence.
4. **New vs returning, if a time axis exists.** Among entities active in the
   period, which are appearing for the first time and which have a prior
   occurrence? A rising total made of new entities and one made of returning
   entities are different findings even at the identical magnitude.

## Exclusions

This is not a second pass at what `relational` or `temporal` already covered.
Do not re-run a correlation or a trend test here — group by the entity first,
always; a check that does not group by the entity does not belong in this
stage.

## Output

Emit a finding for anything material, following the same discipline as
`temporal` — reconcile against the control total, cite every number to a
script, name what would change your conclusion. If nothing about entity-level
behavior is material, emit nothing and say so in your closing note; a stage
that manufactures a finding to justify its own budget costs the reviewer more
than a quiet stage does.
