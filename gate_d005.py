"""
AAL-D-005 pre-publication gate. Stdlib only.

Runs five integrity checks and exits non-zero on any failure:
  1. dataset recompute check (independent second implementation)
  2. corpus shape: 250 cases, 162 breaks / 88 traps, criteria variants intact
  3. prompt leakage: no field that states the answer reaches the prompt
  4. scorer contract tests, including a PERFECT-ORACLE sweep of all 250 cases
  5. per-model error & null-prediction envelope (scorecards under eval_out_d005/)

Usage:  python gate_d005.py [--require model1,model2,...] [--results-dir DIR]

The perfect-oracle sweep in check 4 is the load-bearing test. A scorer whose
denominators are wrong will still look plausible on a single hand-built case;
it shows up immediately when a prediction equal to ground truth fails to score
1.0 on every metric across the whole corpus. That is how the escalation
denominator bug in the first draft of score_d005.py was found.
"""
from __future__ import annotations

import glob
import json
import subprocess
import sys
from pathlib import Path

from d005_eval_common import (FORBIDDEN_CASE_FIELDS, build_prompt, load_cases,
                              printed_numbers)
from score_d005 import aggregate_d005, score_case_d005

HERE = Path(__file__).parent
EXPECT_CASES, EXPECT_BREAKS, EXPECT_TRAPS = 250, 162, 88


def _oracle(case: dict) -> dict:
    """The prediction a model would make if it were exactly right."""
    gt = case["ground_truth"]
    pb = gt["primary_break"] or {}
    return {
        "break_exists": gt["break_exists"],
        "is_explained_move": gt["is_explained_move"],
        "primary_break": ({"category": pb.get("category"), "field": pb.get("field"),
                           "observed_source": pb.get("observed_source"),
                           "expected_value": pb.get("expected_value"),
                           "observed_value": pb.get("observed_value")}
                          if gt["primary_break"] else None),
        "break_amount": gt["break_amount"],
        "attributable_pnl": gt["attributable_pnl"],
        "escalation_required": gt["escalation_required"],
        "escalation_target": gt["escalation_target"],
        "break_owner": gt["break_owner"],
        "resolution_action_type": gt["resolution_action_type"],
        "recommended_action": gt["recommended_action"],
        "severity": gt["severity"],
    }


def check_recompute() -> bool:
    print("== dataset recompute check ==")
    script = HERE / "quality_checks" / "recompute_check_d005.py"
    if not script.exists():
        print("  FAIL: quality_checks/recompute_check_d005.py missing")
        return False
    r = subprocess.run([sys.executable, str(script)], cwd=HERE,
                       capture_output=True, text=True)
    print((r.stdout or r.stderr).strip()[-2000:])
    return r.returncode == 0


def check_shape(cases) -> bool:
    print("\n== corpus shape ==")
    ok = True

    def expect(name, cond, detail=""):
        nonlocal ok
        print(f"  {'PASS' if cond else 'FAIL'}: {name}{(' — ' + detail) if detail and not cond else ''}")
        ok = ok and cond

    breaks = [c for c in cases if c["ground_truth"]["break_exists"]]
    traps = [c for c in cases if not c["ground_truth"]["break_exists"]]
    expect(f"{EXPECT_CASES} cases", len(cases) == EXPECT_CASES, f"got {len(cases)}")
    expect(f"{EXPECT_BREAKS} breaks", len(breaks) == EXPECT_BREAKS, f"got {len(breaks)}")
    expect(f"{EXPECT_TRAPS} traps", len(traps) == EXPECT_TRAPS, f"got {len(traps)}")
    expect("break_exists and is_explained_move are exact inverses",
           all(c["ground_truth"]["break_exists"] != c["ground_truth"]["is_explained_move"]
               for c in cases))
    expect("every break carries a primary_break", all(c["ground_truth"]["primary_break"] for c in breaks))
    expect("no trap carries a primary_break", all(c["ground_truth"]["primary_break"] is None for c in traps))
    expect("every trap's resolution_action_type is no_action",
           all(c["ground_truth"]["resolution_action_type"] == "no_action" for c in traps))
    # the five declared criteria variants must survive any dataset edit
    variants = {json.dumps(c["scoring_criteria"], sort_keys=True) for c in cases}
    expect("5 scoring_criteria variants", len(variants) == 5, f"got {len(variants)}")

    # every break's break_amount must be the magnitude of a printed figure --
    # if a future edit stops printing the residual, value scoring silently
    # becomes an arithmetic task and this catches it
    unprinted = []
    for c in breaks:
        pool = printed_numbers(c)
        amt = c["ground_truth"]["break_amount"]
        if amt is None:
            continue
        if not any(abs(x - p) <= max(1.0, 1e-4 * abs(p)) for x in (amt, -amt) for p in pool):
            unprinted.append(c["case_id"])
    expect("every break_amount appears in the printed material",
           not unprinted, f"{len(unprinted)} missing, e.g. {unprinted[:3]}")

    # DISCLOSURE, not a failure: the derived-expected_value subset
    derived = []
    for c in breaks:
        pool = printed_numbers(c)
        ev = c["ground_truth"]["primary_break"]["expected_value"]
        if not isinstance(ev, (int, float)):
            continue
        if not any(abs(x - p) <= max(1.0, 1e-4 * abs(p)) for x in (ev, -ev) for p in pool):
            derived.append(c["case_id"])
    print(f"  NOTE: {len(derived)} break cases have an expected_value that is NOT printed "
          f"(derivation, not extraction). Scored separately as value_accuracy_derived.")
    return ok


def check_leakage(cases) -> bool:
    """No field that states the answer may reach the prompt body.

    The prompt BODY is everything before the response schema. The schema lists
    the full category menu by design -- that is the label space, not a leak --
    so the body is what gets tested, exactly as gate_d007 does.
    """
    print("\n== prompt leakage ==")
    ok = True
    failures = {}
    for c in cases:
        body = build_prompt(c).split("Return ONLY this JSON object")[0]
        for f in FORBIDDEN_CASE_FIELDS:
            if f in body:                      # the KEY name must never appear
                failures.setdefault(f"key:{f}", []).append(c["case_id"])
        gt = c["ground_truth"]
        pb = gt["primary_break"]
        if pb and pb["category"] in body:
            failures.setdefault("value:category", []).append(c["case_id"])
        if gt["recommended_action"] and gt["recommended_action"] in body:
            failures.setdefault("value:recommended_action", []).append(c["case_id"])
        if c.get("scenario_description") and c["scenario_description"] in body:
            failures.setdefault("value:scenario_description", []).append(c["case_id"])
        if gt["break_owner"] and f'"{gt["break_owner"]}"' in body:
            failures.setdefault("value:break_owner(quoted)", []).append(c["case_id"])
        if f'"{gt["resolution_action_type"]}"' in body:
            failures.setdefault("value:resolution_action(quoted)", []).append(c["case_id"])
    for k, v in sorted(failures.items()):
        print(f"  FAIL: {k} leaked in {len(v)} cases, e.g. {v[:3]}")
        ok = False
    if ok:
        print(f"  PASS: no forbidden key or answer value in any of {len(cases)} prompt bodies")
    # break_source is checked as a key only: its VALUES ("market_data" etc.) are
    # also legitimate substrings of input keys such as market_data_snapshot.
    print("  NOTE: break_source checked as a key; its values collide with real "
          "input key names (market_data_snapshot) so value-matching is not meaningful.")
    return ok


def check_scorer(cases) -> bool:
    print("\n== scorer contract tests ==")
    ok = True

    def expect(name, cond):
        nonlocal ok
        print(f"  {'PASS' if cond else 'FAIL'}: {name}")
        ok = ok and cond

    # (a) PERFECT-ORACLE SWEEP over the whole corpus
    recs = [{"case_id": c["case_id"],
             "runs": [{"prediction": _oracle(c), "score": score_case_d005(c, _oracle(c))}]}
            for c in cases]
    sc = aggregate_d005(recs, 1)
    ideal_zero = {"false_break_rate", "fabrication_rate", "misread_rate"}
    off = []
    for k, v in sc.items():
        if isinstance(v, dict) and "pooled" in v:
            target = 0.0 if k in ideal_zero else 1.0
            if abs(v["pooled"]["accuracy"] - target) > 1e-9:
                off.append((k, v["pooled"]["accuracy"], v["pooled"]["n"]))
    expect(f"perfect oracle scores ideal on all metrics across {len(cases)} cases"
           + (f" (off: {off})" if off else ""), not off)

    # (b) denominators match the corpus
    def n_of(k):
        return (sc.get(k) or {}).get("pooled", {}).get("n", -1)
    expect(f"break-side denominators are {EXPECT_BREAKS}",
           n_of("attribution_category_accuracy") == EXPECT_BREAKS
           and n_of("field_accuracy") == EXPECT_BREAKS
           and n_of("escalation_accuracy") == EXPECT_BREAKS)
    expect(f"trap-side denominators are {EXPECT_TRAPS}",
           n_of("false_break_rate") == EXPECT_TRAPS
           and n_of("trap_attributable_pnl_accuracy") == EXPECT_TRAPS)
    expect("value base = printed + derived, and excludes the no-criterion cases",
           n_of("value_accuracy") == n_of("value_accuracy_printed") + n_of("value_accuracy_derived")
           and sc["value_bases"]["excluded_no_value_criterion"] == 5)

    trap = next(c for c in cases if not c["ground_truth"]["break_exists"])
    brk = next(c for c in cases if c["ground_truth"]["break_exists"]
               and "amount_extraction" in c["scoring_criteria"])
    gtpb = brk["ground_truth"]["primary_break"]

    # (c) over-flagging a trap is caught
    s2 = score_case_d005(trap, {"break_exists": True, "is_explained_move": False,
                                "primary_break": {"category": "BRK-PRICE", "field": "mark_used",
                                                  "observed_source": "front_office_pnl",
                                                  "expected_value": 1.0, "observed_value": 2.0},
                                "break_amount": 1.0, "attributable_pnl": 0,
                                "escalation_required": True, "break_owner": "market_data",
                                "resolution_action_type": "re_mark"})
    expect("trap over-flag -> false_break", s2.get("false_break") is True)
    expect("trap over-flag -> detection wrong", s2["detection_correct"] is False)
    expect("trap over-flag -> trap_escalation wrong", s2.get("trap_escalation_correct") is False)

    # (d) wrong category still counts detection but fails category
    wrong_cat = "BRK-FX" if gtpb["category"] != "BRK-FX" else "BRK-PRICE"
    s3 = score_case_d005(brk, {**_oracle(brk),
                               "primary_break": {**_oracle(brk)["primary_break"],
                                                 "category": wrong_cat}})
    expect("wrong category discriminates", s3["detection_correct"] and not s3["category_correct"])

    # (e) a missed break fails every attribution metric
    s4 = score_case_d005(brk, {"break_exists": False, "is_explained_move": True,
                               "primary_break": None, "break_amount": None,
                               "attributable_pnl": None, "escalation_required": False,
                               "break_owner": None, "resolution_action_type": "no_action"})
    expect("missed break -> category/field/value all false",
           not s4.get("category_correct") and not s4.get("field_correct")
           and not s4.get("value_correct"))

    # (f) an invented number is caught
    s5 = score_case_d005(brk, {**_oracle(brk),
                               "primary_break": {**_oracle(brk)["primary_break"],
                                                 "expected_value": 123456789.01}})
    expect("invented number -> fabricated", s5.get("fabricated") is True)
    expect("oracle -> not fabricated", score_case_d005(brk, _oracle(brk))["fabricated"] is False)
    expect("invented number -> fabricated, NOT misread",
           s5.get("fabricated") is True and s5.get("misread") is False)

    # (f2) a figure that IS printed but belongs to another field -> misread, not fabrication
    pool = sorted(printed_numbers(brk))
    gt_ev = gtpb["expected_value"]
    decoy = next((v for v in pool
                  if not isinstance(gt_ev, (int, float)) or abs(v - gt_ev) > 1.0), None)
    if decoy is not None:
        s6 = score_case_d005(brk, {**_oracle(brk),
                                   "primary_break": {**_oracle(brk)["primary_break"],
                                                     "expected_value": decoy}})
        expect("printed-but-wrong figure -> misread, NOT fabricated",
               s6.get("misread") is True and s6.get("fabricated") is False)

    # (g) a correctly DERIVED value is not charged as fabrication
    derived_case = None
    for c in cases:
        if not c["ground_truth"]["break_exists"]:
            continue
        s = score_case_d005(c, _oracle(c))
        if s.get("value_requires_derivation"):
            derived_case = c
            break
    expect("derived-value case exists in corpus", derived_case is not None)
    if derived_case:
        sd = score_case_d005(derived_case, _oracle(derived_case))
        expect("correct derived value -> not fabricated and value_correct",
               sd["fabricated"] is False and sd.get("value_correct") is True)

    # (h) tolerance behaviour: 0.5 off passes at tol 1.0, 2.0 off fails
    near = {**_oracle(brk)}
    near["primary_break"] = {**near["primary_break"],
                             "expected_value": gtpb["expected_value"] + 0.5}
    far = {**_oracle(brk)}
    far["primary_break"] = {**far["primary_break"],
                            "expected_value": gtpb["expected_value"] + 2.0}
    expect("within tolerance passes", score_case_d005(brk, near).get("value_correct") is True)
    expect("outside tolerance fails", score_case_d005(brk, far).get("value_correct") is False)

    # (i) malformed / errored prediction
    expect("malformed -> error", score_case_d005(brk, {"_error": "x"})["error"] is True)
    expect("non-dict -> error", score_case_d005(brk, "nope")["error"] is True)

    # (j) the unscored criterion is disclosed, not dropped
    expect("action_recommendation disclosed as unscored",
           "action_recommendation" in sc.get("unscored_criteria", {}))
    return ok


RESULTS_DIR = "eval_out_d005"
if "--results-dir" in sys.argv:
    RESULTS_DIR = sys.argv[sys.argv.index("--results-dir") + 1]


def check_models(require) -> bool:
    print("\n== per-model envelope ==")
    print(f"  scorecards from: {RESULTS_DIR}")
    paths = sorted(glob.glob(str(HERE / RESULTS_DIR / "scorecard_d005_*.json")))
    if not paths:
        print("  (no model scorecards yet — skipping)")
        return not require
    ok = True
    seen = set()
    for p in paths:
        sc = json.loads(Path(p).read_text())
        model = sc.get("model", Path(p).stem)
        seen.add(model)
        errs = sc.get("n_errors", 0)
        det = (sc.get("detection_accuracy") or {}).get("pooled", {}).get("accuracy")
        bad = errs > sc.get("n_runs_total", 0) * 0.05
        if sc.get("scorer_version") != "d005-score-v1.0.0":
            print(f"  {model}: FAIL scorer_version={sc.get('scorer_version')} (stale scorecard)")
            ok = False
        print(f"  {model}: errors={errs} detection={det}  {'FAIL' if bad else 'ok'}")
        ok = ok and not bad
    if require:
        missing = [m for m in require if m not in seen]
        if missing:
            print(f"  FAIL: required models missing: {missing}")
            ok = False
    return ok


def main():
    require = []
    if "--require" in sys.argv:
        require = sys.argv[sys.argv.index("--require") + 1].split(",")
    cases = load_cases()
    results = [check_recompute(), check_shape(cases), check_leakage(cases),
               check_scorer(cases), check_models(require)]
    print("\nGATE:", "PASS — dataset, prompt, scorer and results are clean."
          if all(results) else "FAIL")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
