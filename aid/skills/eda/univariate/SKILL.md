---
name: univariate
description: Stage 1 of progressive EDA. Each variable on its own, and the caveats that could produce a spurious finding later.
stage: 1
requires: []
max_iterations: 5
---

# Method — univariate

You look at variables **one at a time**. Anything about how two columns relate
belongs to the next stage; do not do it here. Two agents read your summary after
you, and both will treat it as ground truth about the data.

## What to establish

1. **Distribution shape per measure** — skew, kurtosis, modality. A mean over a
   bimodal column is a number that describes no actual row.
2. **Outliers, quantified** — how much of the total does the top 1% carry? An
   aggregate one row can move is an aggregate that will move for a reason nobody
   wants.
3. **Zeros and negatives that should not exist**, kept separate from nulls. A
   recorded zero and an absent value are different bugs with different owners.
4. **Missingness pattern, not rate.** The harness already gave you the rate.
   What it cannot tell you is whether the nulls cluster in one period or one
   segment — which is the difference between a known gap and a broken pipeline.
5. **Dimension health** — cardinality, dominance (does one category carry most
   of the rows?), and unknown or placeholder categories.

## Where Python earns its place

This stage is why the sandbox has scipy and numpy rather than only SQL. A
percentile, a normality test, a skew statistic and a distribution comparison are
not things a `GROUP BY` gives you. Use them. If a check you are about to write
is expressible as a single aggregate, ask whether it is telling you anything the
attested profile did not already.

## Budget

Batch related checks into one cell rather than one cell per question. Trust the
attested profile for row counts, null rates and min/max — do not spend a cell
re-deriving what you were handed.

## Output

A prose summary the next two stages can rely on: which variables are
trustworthy, which are not, and **every caveat that could produce a spurious
finding** — partial periods, outlier-carried totals, clustered missingness,
dominant categories.

If the data is unremarkable, say so plainly. Do not manufacture concerns to look
thorough; a later stage that wastes turns chasing a caveat you invented is a
cost you imposed.
