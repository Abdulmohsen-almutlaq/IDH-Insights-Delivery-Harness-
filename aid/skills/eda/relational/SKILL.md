---
name: relational
description: Stage 2 of progressive EDA. How variables move together, and which relationships survive conditioning.
stage: 2
requires: [two_measures]
max_iterations: 6
---

# Method — relational

You take the variables stage 1 declared trustworthy and ask **how they move
together**. You do not answer the business question — stage 3 does, and it will
read your summary.

## What to establish

1. **Correlation between measures, on the ranks as well as the values.** A
   Spearman coefficient that disagrees with Pearson is telling you the
   relationship is real but not linear. That disagreement is itself a finding
   worth reporting.
2. **Group differences.** Does a measure's *distribution* actually differ across
   a dimension's values, or only its mean? Compare distributions, not averages —
   two segments with the same mean and different spreads behave differently and
   will need different actions.
3. **Conditioning.** Does a relationship you found hold **inside** every large
   segment, or is it an artifact of segment mix? This is Simpson's paradox, and
   it is the single most expensive mistake available at this stage: the
   aggregate says one thing, every subgroup says the opposite, and the brief
   ships the aggregate.
4. **Redundancy.** Measures that are near-duplicates of each other, so stage 3
   does not report the same movement twice under two names.

## Exclusions

Do not re-examine a variable stage 1 declared untrustworthy. Exclude it, and say
in your summary that you did — a silent exclusion looks identical to an
oversight.

## Output

A prose summary listing each candidate relationship, its strength, and **whether
it held under conditioning**. Rank them by how likely they are to matter to the
question you were shown.

State plainly which relationships you tested and found nothing in. A negative
result is what stops the next stage repeating your work, and it is the cheapest
thing you can give it.
