---
name: temporal
description: Stage 3 of progressive EDA. Trend, seasonality and segment decomposition — the stage that answers the watch question.
stage: 3
requires: []
max_iterations: 15
---

# Method — temporal and segment

You have stage 1's data-quality caveats and stage 2's candidate relationships.
Now **answer the watch question**, or state that nothing cleared the materiality
floor.

## What to establish

1. **Establish the trend before interpreting any change.** A drop against a
   rising trend and the same drop against a falling one are different findings
   with different recommended actions.
2. **Separate seasonality from level shift.** If the data spans enough periods,
   compare like-for-like periods before comparing adjacent ones. A period that
   is seasonally lower than the one before it is not news.
3. **Decompose by the watch's dimensions.** Which segment actually moved, and is
   the overall movement just that one segment, or is it broad? "The measure fell
   8%" and "it fell 8% because one segment fell 40%" are different briefs.
4. **Check stage 1's caveats before emitting.** A partial current period and an
   outlier-driven spike are the two ways to ship a confident wrong answer, and
   both were already flagged for you.
5. **Size every claim in the measure's own units**, then check it against the
   materiality floor *for that measure by name*.

## Emitting

Call `emit_finding` for each decision-ready result. Every evidence id is checked
against the scripts that actually ran — an id you did not produce is rejected,
and the rejection is recorded.

Name the measure in `metric` using exactly the vocabulary of the control totals
you were given. A name you invent selects no floor and silently falls back to
the watch-level default, which for a watch reporting two measures in different
units means one of them is judged against a threshold in the other's unit.

## Output

If nothing clears the floor, **say so explicitly** rather than emitting a
marginal finding. An honest all-clear is a result. A manufactured finding is a
liability, and it is one a reviewer will discard anyway.
