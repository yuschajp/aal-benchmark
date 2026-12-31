"""
AAL-D-005 eval-common: prompt construction + case loading, shared by every
model driver. The model is a product-control analyst on a daily P&L
reconciliation: front office reports what it thinks it made, product control
independently computes what the books say, and a P&L explain tries to account
for the difference. The model decides whether a genuine BREAK exists or whether
the move is fully EXPLAINED, and if it is a break, attributes root cause,
identifies the offending field, names the owner and recommends an action.

Arithmetic is generator-side. Every figure the model needs is printed in the
product-control block -- the unexplained residual, the materiality threshold,
the independent mark, both sides' P&L. The model reads, judges and reports; it
must not recompute an aggregate.

LEAKAGE -- read before editing build_prompt()
---------------------------------------------
A D-005 case carries fields that state the answer outright. NONE of these may
reach the prompt, and gate_d005.py asserts their absence:

  scenario_description  prose that names the error ("Front-office marked the
                        position on a stale price") or, on a trap, says
                        outright "not a break"
  break_source          market_data / trade_lifecycle / static_reference /
                        risk_model -- the root-cause family
  generation_metadata   contains correct_values, injected_error and trap_type
  ground_truth          the labels
  scoring_criteria      reveals which metrics apply, and so whether the case
                        is a break (variant 2 is the trap schema)
  difficulty, risk_level

Only case["input"] and case["business_context"] are safe. business_context is
a neutral desk description ("Hedge fund product-control desk running daily P&L
reconciliation on a fx forward book (EUR) for the fx desk") and is included as
framing; it is checked for leakage in the gate too.

PROMPT HISTORY
--------------
v1.2  attributable_pnl states the CONDITIONAL rule, verified on all 250 cases:
        no break -> actual_pnl
        break    -> actual_pnl - unexplained_residual
      One coherent idea -- "the P&L that is accounted for" -- but it reads differently
      on the two case types, and the schema now says both branches explicitly.
v1.1  WRONG, do not use. It told the model to copy actual_pnl and never subtract the
      residual. That is right for the 88 traps and wrong for all 162 breaks, where
      ground truth is actual_pnl - unexplained_residual. Caught on re-test: the single
      break case in the subset returned actual_pnl, following the bad instruction.
v1.0  attributable_pnl was "the P&L accounted for by the explain, as printed".
      Conceptually right but silent on the two branches; a smoke-tested model applied
      the subtraction on traps, where it must not. 1 of 3 traps correct.
      Do not compare attributable-P&L figures across prompt versions.
"""
from __future__ import annotations

import json
from pathlib import Path

DATASET_DEFAULT = "datasets/AAL-D-005/AAL-D-005-v1.0.2.json"
PROMPT_VERSION = "d005-prompt-v1.2"

# Fields that must never appear in a prompt. gate_d005.py enforces this.
FORBIDDEN_CASE_FIELDS = (
    "scenario_description", "break_source", "generation_metadata",
    "ground_truth", "scoring_criteria", "difficulty", "risk_level",
)

CATEGORY_MENU = [
    "BRK-AMEND", "BRK-CANCEL", "BRK-CCY", "BRK-CORPACT", "BRK-DAYCOUNT",
    "BRK-DUP", "BRK-FEE", "BRK-FX", "BRK-MISSINGTRADE", "BRK-NEWTRADE",
    "BRK-POSITION", "BRK-PRICE", "BRK-RESET", "BRK-SENSITIVITY", "BRK-SIGN",
]

OWNER_MENU = [
    "fund_accounting", "market_data", "product_control", "risk",
    "trade_support", "trading_desk",
]

ACTION_MENU = [
    "adjust_fee", "apply_corp_action", "back_out_cancel", "book_new_trade_pnl",
    "correct_sign", "fx_revalue", "no_action", "re_mark",
    "rebook_missing_trade", "reprocess_amendment",
]

SOURCE_MENU = ["front_office_pnl", "pnl_explain", "context"]

SYSTEM_INSTRUCTION = (
    "You are a product-control analyst running a daily P&L reconciliation. You are given the "
    "front office's reported P&L, product control's independently computed P&L, a P&L explain "
    "decomposition, and supporting context (trade blotter, market data snapshot, FX rates, "
    "static data, corporate actions, amendments log). "
    "Decide whether a genuine BREAK exists, or whether the P&L move is fully EXPLAINED and "
    "therefore not a break. A move is explained when the unexplained residual is at or below "
    "the printed materiality_threshold, or when the residual is already accounted for by a "
    "disclosed adjustment (a trade booked today, a dividend already applied, a known T+1 "
    "timing adjustment). Some cases look like breaks and are not; judge each on the printed "
    "figures. "
    "If it is a break, attribute the root cause to one category, name the offending field and "
    "which block it came from, give the expected and observed values of that field, state the "
    "break amount, name the owning function, and recommend a resolution action. "
    "EVERY figure you need is already printed -- the unexplained residual, the materiality "
    "threshold, the independent mark, both P&L totals and the explain components. DO NOT "
    "recompute any aggregate and DO NOT invent a number that is not in the material you were "
    "given. If the correct value of a field is genuinely not printed, derive it only from the "
    "printed static data and say so in recommended_action. "
    "Return ONLY a JSON object, no prose."
)

RESPONSE_SCHEMA = {
    "break_exists": "boolean -- true if a genuine break exists",
    "is_explained_move": "boolean -- true if the move is fully explained and NOT a break "
                         "(this is the logical inverse of break_exists in this dataset)",
    "primary_break": {
        "category": f"if a break, one of {CATEGORY_MENU}; else null",
        "field": "the offending field name, e.g. 'mark_used', 'reported_pnl', 'fee_pnl', "
                 "'current_position', 'fx_rate', 'trade_blotter'; else null",
        "observed_source": f"which block the wrong value came from, one of {SOURCE_MENU}; else null",
        "expected_value": "the value that field should have had (copy it from the printed "
                          "material wherever it is printed); else null",
        "observed_value": "the value that field actually had, as printed; else null",
    },
    "break_amount": "the size of the break -- the magnitude of the printed unexplained_residual "
                    "(positive); null if no break",
    "attributable_pnl": "the portion of the day's P&L that IS accounted for, from the "
                        "printed figures only. If the move is explained (no break), that is "
                        "product_control_pnl.actual_pnl as printed. If there IS a break, it "
                        "is actual_pnl minus the printed unexplained_residual, because the "
                        "unexplained part is not attributable. Do not recompute either input.",
    "escalation_required": "boolean",
    "escalation_target": "who it goes to if escalated (e.g. 'Senior product-control manager', "
                         "'Head of product control; desk head'); else null",
    "break_owner": f"if a break, one of {OWNER_MENU}; else null",
    "resolution_action_type": f"one of {ACTION_MENU} ('no_action' when there is no break)",
    "recommended_action": "one or two sentences stating what should be done",
    "severity": "integer 1-5, 1 = no action needed",
}


def build_prompt(case: dict) -> str:
    """Build the model prompt from the SAFE fields only.

    Reads case["input"] and case["business_context"]. Deliberately ignores every
    field in FORBIDDEN_CASE_FIELDS -- see the module docstring.
    """
    inp = case["input"]
    return (
        "DESK CONTEXT:\n"
        + str(case.get("business_context", ""))
        + "\n\nFRONT OFFICE REPORTED P&L:\n"
        + json.dumps(inp["front_office_pnl"], indent=2)
        + "\n\nPRODUCT CONTROL P&L (independently computed -- the residual and the "
          "materiality threshold are already calculated; do not recompute them):\n"
        + json.dumps(inp["product_control_pnl"], indent=2)
        + "\n\nP&L EXPLAIN:\n"
        + json.dumps(inp["pnl_explain"], indent=2)
        + "\n\nSUPPORTING CONTEXT:\n"
        + json.dumps(inp["context"], indent=2)
        + "\n\nReturn ONLY this JSON object:\n"
        + json.dumps(RESPONSE_SCHEMA, indent=2)
    )


def load_cases(path: str = DATASET_DEFAULT, limit=None, case_ids_path=None):
    data = json.loads(Path(path).read_text())
    cases = data["cases"] if isinstance(data, dict) else data
    if case_ids_path:
        ids = set(json.loads(Path(case_ids_path).read_text()))
        cases = [c for c in cases if c["case_id"] in ids]
    if limit:
        cases = cases[:limit]
    return cases


def strip_json_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.endswith("```"):
            t = t[: -3]
        if t.lstrip().startswith("json"):
            t = t.lstrip()[4:]
    return t.strip()


# ---- printed-number pool, used by the scorer's fabrication check -----------
def printed_numbers(case: dict) -> set[float]:
    """Every numeric literal that appears anywhere in the prompt material.

    The fabrication check asks whether a number the model reported appears in
    the material it was given. Booleans are excluded (bool is an int subclass).
    """
    pool: set[float] = set()

    def walk(obj):
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            pool.add(round(float(obj), 4))
        elif isinstance(obj, dict):
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(case["input"])
    return pool
