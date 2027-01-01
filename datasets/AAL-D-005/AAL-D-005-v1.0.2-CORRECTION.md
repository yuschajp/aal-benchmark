# AAL-D-005 v1.0.2: cross-currency residual correction (2026-12-30)

## What was wrong

In AAL-D-005 v1.0, the currency-conversion break category (BRK-CCY) printed a risk explain
denominated in the **front-office** currency next to a product-control P&L denominated in a
**different** currency, and printed the difference between the two as the unexplained
residual. The subtraction crossed currencies.

The category has exactly five members, and all five were affected. This is not five cases out
of a category that otherwise held: it is the whole of BRK-CCY.

| Case | Front-office ccy | Product-control ccy | Instrument |
|---|---|---|---|
| AAL-D-005-158 | EUR | USD | FX forward |
| AAL-D-005-159 | GBP | JPY | Cross-currency swap |
| AAL-D-005-160 | GBP | USD | FX forward |
| AAL-D-005-161 | CHF | EUR | FX forward |
| AAL-D-005-162 | CHF | EUR | Bond |

On case 159 the explain was in GBP and the books in JPY, so the printed residual understated
the break by a factor of roughly 120.

## What v1.0.1 did, and why it was not enough

v1.0.1 corrected `ground_truth.break_amount` to the converted figure but left the case
documents unchanged. The result is worse than either version alone: the amount the answer key
named no longer appeared anywhere in the material the model was shown. AAL's own
pre-publication gate fails v1.0.1 on exactly that test — *every break amount appears in the
printed material: 5 missing*.

v1.0.1 also signed one break amount and no other. Case 162 is the only negative
`break_amount` among 162 breaks in that version; the corpus convention everywhere else is
that `break_amount` is a magnitude and the sign lives in the printed residual and in
`generation_metadata.correct_values.correct_residual`.

## Corrected values

The explain components are converted into the product-control currency, the residual is
recomputed from the converted total, and both the printed document and the ground truth are
updated together.

| Case | Conversion | Rate | v1.0 printed residual | v1.0.2 printed residual | v1.0.2 `break_amount` |
|---|---|---|---|---|---|
| AAL-D-005-158 | EUR to USD | 1.084200 | 92,462.39 | 95,920.32 | 95,920.32 |
| AAL-D-005-159 | GBP to JPY | 201.458003 | 70,972.05 | 8,526,118.23 | 8,526,118.23 |
| AAL-D-005-160 | GBP to USD | 1.271200 | 82,102.93 | 79,020.03 | 79,020.03 |
| AAL-D-005-161 | CHF to EUR | 1.058661 | 168,476.40 | 179,351.73 | 179,351.73 |
| AAL-D-005-162 | CHF to EUR | 1.058661 | -194,061.53 | -189,846.26 | 189,846.26 |

No other case changed. Across the dataset the only other edit is `benchmark_version`, now
`1.0.2`, and a `version_history` entry on each of the five. The other 245 cases are
byte-identical to v1.0, and their prompts are unchanged — 245 of 250 prompts are identical
between v1.0 and v1.0.2.

## Conversion convention

Each rate is the one **the case itself discloses** in `input.context.fx_rates`. Where the pair
is not quoted directly it is resolved through USD, and an inverse quote is used where only the
reciprocal is published. No rate is supplied from outside the case.

The converted **total** is rounded to the cent first, and the eight explain components are then
tied to that total exactly, with any rounding drift of a cent absorbed into the largest
component. This is deliberate: the recompute check sums the printed components, so components
rounded independently would leave the printed document failing to reconcile with itself by a
cent.

`pnl_explain` now carries an explicit `explain_ccy` field on the repaired cases, so the
currency of the explain is stated rather than inferred.

## Sign convention

`break_amount` is a magnitude on all 162 breaks. The signed figure appears in the printed
`unexplained_residual` and in `generation_metadata.correct_values.correct_residual`.
`generation_metadata.injected_error.magnitude` is likewise positive on every case, matching
v1.0.

## Effect on published figures

None. Model evaluation results for AAL-D-005 are withheld, and the dataset-level counts are
unaffected: 250 cases, 162 breaks across 15 categories, 88 explained-move traps.

Internally, the evaluated model was **re-run** on the five changed prompts rather than
re-scored, because the prompt text changed on those cases. The re-run moved no headline
metric.

v1.0 and v1.0.1 are retained in `datasets/AAL-D-005/` rather than deleted, so figures
published against them remain reproducible.

## Why construction did not catch it

`recompute_check_d005.py` validates arithmetic, not units. It sums the printed explain
components, compares the total against the printed residual, and has no notion of currency —
so a residual computed by subtracting GBP from JPY reconciles perfectly against itself. The
check is unchanged and would pass the same defect again. A unit assertion is owed here and is
not yet written.

**Update (2027-01-01):** the unit assertion is now written. `recompute_check_d005.py` checks,
before subtracting, that the explain (its `explain_ccy` where printed, otherwise the front
office's `reported_ccy`) and the product-control `actual_ccy` are the same currency. It fails
v1.0 and v1.0.1 on exactly the five BRK-CCY cases and passes v1.0.2. The check's default
dataset is now v1.0.2; the original v1.0 batches still fail it, as they should.

What caught v1.0.1 was a different gate test — that every break amount appears in the printed
material — and only because by then the ground truth had moved away from the document. Had
v1.0.1 updated both together with the same unconverted arithmetic, nothing in the gate would
have objected.

These five cases exist to test whether a model notices a currency error. The generator made
one.
