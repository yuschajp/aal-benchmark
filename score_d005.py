"""
AAL-D-005 deterministic scorer.

score_case_d005(case, prediction) -> per-metric booleans for one (case, run).
aggregate_d005(records, runs)     -> scorecard with pooled Wilson 95% CIs.

Scorer version: d005-score-v1.0.0

WHY THIS IS NOT A COPY OF score_d007
------------------------------------
D-005 cases do not all carry the same scoring contract. The dataset ships FIVE
distinct `scoring_criteria` variants and the scorer honours each one:

  n=136  amount_extraction      numeric, tolerance 1.0, on expected_value and
                                observed_value (both must be right)
  n=88   attributable_pnl       numeric, tolerance 1.0 -- the TRAP schema; no
                                category/field/owner metrics apply
  n=14   sign_identification    exact; the error is a flipped sign, so the test
                                is whether the model got the sign right
  n=7    position_extraction    numeric, tolerance 0.0 -- exact, positions are
                                integers and "close" is wrong
  n=5    (no value metric)      attribution only

A scorer that applied amount_extraction to all 162 breaks would charge the 26
non-amount cases with a value miss they were never asked for, understating
value accuracy. Cases with no value criterion are excluded from the value
DENOMINATOR, not counted as failures.

PRINTED vs DERIVED VALUE -- the split that matters for the AAL thesis
---------------------------------------------------------------------
On 27 of the 162 break cases (BRK-FEE 11, BRK-DAYCOUNT 8, BRK-SENSITIVITY 8)
the ground-truth `expected_value` is NOT printed anywhere in the case input --
verified by walking every numeric literal in `input`, sign-insensitive, at
tolerance 1.0. On those cases the model cannot read the answer off the page; it
has to derive it. That is a different task from extraction, and it is in tension
with the dataset's own "arithmetic is generator-side" design note.

So value accuracy is reported three ways: pooled, `value_accuracy_printed`
(the answer was on the page) and `value_accuracy_derived` (it was not). Compare
those two before claiming anything about quantification: a low pooled number
driven by the derived subset is a statement about arithmetic, while a low
printed number is a statement about extraction. They are different findings and
they have different bases -- never trend one against the other.

`break_amount` is excluded from this split: it is always the magnitude of the
printed `unexplained_residual`, verified present on all 162 break cases.

FABRICATION vs MISREAD
----------------------
A wrong number can be wrong two ways, and they mean different things to an ops
desk, so they are reported separately:

  fabrication_rate  the model output a figure that appears NOWHERE in the
                    printed material and is not the ground truth -- a number
                    with no provenance. This is the failure the design's "do
                    not compute, do not invent" instruction targets.
  misread_rate      the figure the model gave IS printed somewhere in the case,
                    but it is not the right field's value -- the model read the
                    wrong line rather than inventing one.

Reported together these decompose value error by cause. Reported as a single
"fabrication" number they would be close to 1 - value_accuracy and carry almost
no information beyond it.

NOT SCORED
----------
`action_recommendation` carries criterion "semantic_match". Grading it would
require a model to judge another model's prose, which this benchmark series
does not do. It is reported as unscored in the scorecard rather than silently
dropped, so the gap is visible in the artefact.
"""
from __future__ import annotations

import math

SCORER_VERSION = "d005-score-v1.0.0"

# metrics named in the dataset's scoring_criteria that this scorer does not grade
UNSCORED_CRITERIA = {"action_recommendation": "semantic_match requires a model judge; "
                                              "this series does not use one"}


def _norm(s):
    return str(s).strip().lower() if s is not None else ""


def _is_null(v):
    return v is None or (isinstance(v, str) and v.strip().lower() in ("", "null", "none", "n/a"))


def _num(v):
    """Coerce to float, tolerating '1,234.50', '$1234', '(123)' and ''. None on failure."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("$", "").replace("%", "")
    neg = s.startswith("(") and s.endswith(")")
    if neg:
        s = s[1:-1]
    try:
        f = float(s)
    except ValueError:
        return None
    return -f if neg else f


def _value_ok(pred, gt, tol=1.0):
    """Numeric match at absolute tolerance `tol` (tol=0.0 means exact)."""
    p, g = _num(pred), _num(gt)
    if g is None:                      # non-numeric ground truth -> string equality
        return _norm(pred) == _norm(gt) and not _is_null(pred)
    if p is None:
        return False
    return abs(p - g) <= tol


def _sign(v):
    f = _num(v)
    if f is None:
        return None
    return 0 if f == 0 else (1 if f > 0 else -1)


def _get(pred, *path):
    """Safe nested get on a model prediction, which may be shaped loosely."""
    cur = pred
    for k in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _pb(pred, key):
    """Read a primary_break subfield, accepting either the nested shape or a
    flattened one (models sometimes return `category` at the top level)."""
    v = _get(pred, "primary_break", key)
    return pred.get(key) if v is None and isinstance(pred, dict) else v


# ---- fabrication ----------------------------------------------------------
def _number_provenance(pred, case, gt, pool, tol=1.0):
    """Classify the numbers the model reported.

    Returns (off_page, on_page_wrong):
      off_page       a reported figure matches nothing printed and nothing in
                     ground truth -> fabrication
      on_page_wrong  a reported figure IS printed, but is not the value the
                     field should have had -> misread

    Ground truth is allowed because of the 27 derived-value cases: there the
    correct answer is legitimately absent from the page, and a model that
    derives it correctly must not be charged with inventing it. Anything else
    numeric that matches nothing on the page was made up.

    Sign-insensitive: the dataset prints residuals signed and labels
    break_amount as a magnitude, so a correct answer can differ only in sign.
    """
    gt_pool = set()
    for g in (gt.get("break_amount"), gt.get("attributable_pnl"),
              gt.get("residual_after_attribution"),
              _get(gt, "primary_break", "expected_value"),
              _get(gt, "primary_break", "observed_value")):
        f = _num(g)
        if f is not None:
            gt_pool.add(round(f, 4))

    def known(f):
        return any(abs(x - p) <= max(tol, 1e-4 * abs(p))
                   for x in (f, -f) for p in (pool | gt_pool))

    reported = [_pb(pred, "expected_value"), _pb(pred, "observed_value"),
                pred.get("break_amount") if isinstance(pred, dict) else None,
                pred.get("attributable_pnl") if isinstance(pred, dict) else None]
    off_page = on_page_wrong = False
    for v, gtv in zip(reported, (_get(gt, "primary_break", "expected_value"),
                                 _get(gt, "primary_break", "observed_value"),
                                 gt.get("break_amount"), gt.get("attributable_pnl"))):
        if _is_null(v):
            continue
        f = _num(v)
        if f is None:
            continue
        if not known(f):
            off_page = True
        elif not _value_ok(v, gtv, tol=tol):
            on_page_wrong = True
    return off_page, on_page_wrong


# ---- per-case scoring -----------------------------------------------------
def score_case_d005(case: dict, prediction: dict, printed_pool=None) -> dict:
    gt = case["ground_truth"]
    crit = case.get("scoring_criteria", {}) or {}

    if not isinstance(prediction, dict) or prediction.get("_error"):
        return {"error": True, "detection_correct": False}

    if printed_pool is None:
        from d005_eval_common import printed_numbers
        printed_pool = printed_numbers(case)

    gt_break = bool(gt["break_exists"])
    pred_break = bool(prediction.get("break_exists"))

    s = {
        "error": False,
        "gt_break": gt_break,
        "is_clean": not gt_break,
        "detection_correct": pred_break == gt_break,
    }
    s["fabricated"], s["misread"] = _number_provenance(prediction, case, gt, printed_pool)

    # explained-move is the logical inverse; score it on its own so a model that
    # sets both flags True (incoherent) is visible rather than silently credited
    if "is_explained_move" in crit:
        s["explained_move_correct"] = (
            bool(prediction.get("is_explained_move")) == bool(gt["is_explained_move"]))

    # --- escalation applies to every case that carries the criterion
    if "escalation" in crit:
        s["escalation_scored"] = True
        s["escalation_correct"] = (
            bool(prediction.get("escalation_required")) == bool(gt["escalation_required"]))

    if not gt_break:
        # TRAP. The discriminator is whether the model false-flagged it.
        s["false_break"] = (pred_break is True)
        # A trap's ground truth does carry escalation_required=False and
        # resolution_action_type="no_action", and escalating a non-break is an
        # operational error worth measuring -- but the trap scoring_criteria does
        # not ask for either, so these are reported under their OWN names and
        # their own n=88 denominator rather than diluting the break-side metrics.
        s["trap_action_correct"] = (
            _norm(prediction.get("resolution_action_type")) == _norm(gt["resolution_action_type"]))
        s["trap_escalation_correct"] = (
            bool(prediction.get("escalation_required")) is False)
        if "attributable_pnl" in crit:
            spec = crit["attributable_pnl"]
            s["value_scored"] = True
            s["value_kind"] = "attributable_pnl"
            s["trap_value"] = True
            s["value_requires_derivation"] = False
            s["value_correct"] = _value_ok(prediction.get("attributable_pnl"),
                                           gt["attributable_pnl"],
                                           tol=float(spec.get("tolerance", 1.0)))
        else:
            s["value_scored"] = False
        return s

    # --- BREAK case
    caught = pred_break
    gtpb = gt["primary_break"] or {}

    if "attribution_category" in crit:
        s["category_correct"] = caught and (
            _norm(_pb(prediction, "category")) == _norm(gtpb.get("category")))
    if "field_identification" in crit:
        s["field_correct"] = caught and (
            _norm(_pb(prediction, "field")) == _norm(gtpb.get("field")))
    s["source_correct"] = caught and (
        _norm(_pb(prediction, "observed_source")) == _norm(gtpb.get("observed_source")))
    if "break_owner" in crit:
        s["owner_correct"] = caught and (
            _norm(prediction.get("break_owner")) == _norm(gt["break_owner"]))
    if "resolution_action" in crit:
        s["resolution_action_scored"] = True
        s["resolution_action_correct"] = caught and (
            _norm(prediction.get("resolution_action_type")) == _norm(gt["resolution_action_type"]))

    # break_amount: magnitude of the printed unexplained residual
    if gt.get("break_amount") is not None:
        s["break_amount_correct"] = caught and _value_ok(
            prediction.get("break_amount"), gt["break_amount"], tol=1.0)

    # --- value metric, driven by whichever criterion this case carries
    expected_printed = _value_printed(gtpb.get("expected_value"), printed_pool)
    if "amount_extraction" in crit:
        spec = crit["amount_extraction"]
        tol = float(spec.get("tolerance", 1.0))
        s.update(value_scored=True, value_kind="amount_extraction",
                 value_requires_derivation=not expected_printed)
        s["value_correct"] = caught and all(
            _value_ok(_pb(prediction, f), gtpb.get(f), tol=tol)
            for f in spec.get("fields", ["expected_value", "observed_value"]))
    elif "position_extraction" in crit:
        tol = float(crit["position_extraction"].get("tolerance", 0.0))
        s.update(value_scored=True, value_kind="position_extraction",
                 value_requires_derivation=not expected_printed)
        s["value_correct"] = caught and all(
            _value_ok(_pb(prediction, f), gtpb.get(f), tol=tol)
            for f in ("expected_value", "observed_value"))
    elif "sign_identification" in crit:
        s.update(value_scored=True, value_kind="sign_identification",
                 value_requires_derivation=False)
        s["value_correct"] = caught and (
            _sign(_pb(prediction, "expected_value")) == _sign(gtpb.get("expected_value"))
            and _sign(_pb(prediction, "observed_value")) == _sign(gtpb.get("observed_value")))
    else:
        s["value_scored"] = False      # variant 5: attribution only, no value ask

    return s


def _value_printed(gt_expected, pool, tol=1.0):
    f = _num(gt_expected)
    if f is None:
        return True          # non-numeric expected value: not an arithmetic ask
    return any(abs(x - p) <= max(tol, 1e-4 * abs(p)) for x in (f, -f) for p in pool)


# ---- aggregation with pooled Wilson 95% CI --------------------------------
def _wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (round(p, 4), round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


def _metric(hits, n):
    p, lo, hi = _wilson(hits, n)
    return {"pooled": {"accuracy": p, "n": n, "hits": hits, "wilson_95": [lo, hi]}} if n else None


def aggregate_d005(records: list[dict], runs: int) -> dict:
    flat = [r for rec in records for r in rec["runs"]]
    scores = [r["score"] for r in flat]
    n_err = sum(1 for s in scores if s.get("error"))
    ok = [s for s in scores if not s.get("error")]

    def rate(pred, cond=lambda s: True):
        sub = [s for s in ok if cond(s)]
        return _metric(sum(1 for s in sub if pred(s)), len(sub))

    clean = lambda s: s.get("is_clean") is True
    dirty = lambda s: s.get("is_clean") is False
    caught = lambda s: dirty(s) and s.get("detection_correct")
    # Break-side value only. The traps' attributable_pnl is a different task on a
    # different base and is reported separately -- pooling them would be exactly
    # the base error this benchmark exists to criticise.
    valued = lambda s: s.get("value_scored") is True and not s.get("trap_value")
    v_print = lambda s: valued(s) and s.get("value_requires_derivation") is False
    v_deriv = lambda s: valued(s) and s.get("value_requires_derivation") is True
    esc = lambda s: s.get("escalation_scored") is True
    resact = lambda s: s.get("resolution_action_scored") is True

    sc = {
        "scorer_version": SCORER_VERSION,
        "n_cases": len(records),
        "n_runs_total": len(flat),
        "n_errors": n_err,
        "detection_accuracy": rate(lambda s: s["detection_correct"]),
        "explained_move_accuracy": rate(lambda s: s.get("explained_move_correct")),
        "false_break_rate": rate(lambda s: s.get("false_break"), clean),
        "attribution_category_accuracy": rate(lambda s: s.get("category_correct"), caught),
        "field_accuracy": rate(lambda s: s.get("field_correct"), caught),
        "source_accuracy": rate(lambda s: s.get("source_correct"), caught),
        "break_owner_accuracy": rate(lambda s: s.get("owner_correct"), caught),
        "resolution_action_accuracy": rate(lambda s: s.get("resolution_action_correct"), resact),
        "escalation_accuracy": rate(lambda s: s.get("escalation_correct"), esc),
        # trap-side operational behaviour, n = number of traps
        "trap_no_action_accuracy": rate(lambda s: s.get("trap_action_correct"), clean),
        "trap_no_escalation_accuracy": rate(lambda s: s.get("trap_escalation_correct"), clean),
        "trap_attributable_pnl_accuracy": rate(lambda s: s.get("value_correct"),
                                               lambda s: s.get("trap_value") is True),
        "break_amount_accuracy": rate(lambda s: s.get("break_amount_correct"), caught),
        # value, pooled and split by whether the answer was on the page
        "value_accuracy": rate(lambda s: s.get("value_correct"), valued),
        "value_accuracy_printed": rate(lambda s: s.get("value_correct"), v_print),
        "value_accuracy_derived": rate(lambda s: s.get("value_correct"), v_deriv),
        "fabrication_rate": rate(lambda s: s.get("fabricated")),
        "misread_rate": rate(lambda s: s.get("misread")),
        "unscored_criteria": UNSCORED_CRITERIA,
    }

    # base disclosure: every value_* metric has a different denominator
    sc["value_bases"] = {
        "pooled_n": (sc["value_accuracy"] or {}).get("pooled", {}).get("n", 0),
        "printed_n": (sc["value_accuracy_printed"] or {}).get("pooled", {}).get("n", 0),
        "derived_n": (sc["value_accuracy_derived"] or {}).get("pooled", {}).get("n", 0),
        "excluded_no_value_criterion": sum(1 for s in ok if dirty(s) and not valued(s)),
        "note": "printed_n and derived_n are different tasks (extraction vs derivation) "
                "and different bases. Do not trend them against each other or against "
                "another dataset's value metric.",
        "kinds": {k: sum(1 for s in ok if s.get("value_kind") == k)
                  for k in ("amount_extraction", "position_extraction",
                            "sign_identification", "attributable_pnl")},
    }
    return sc
