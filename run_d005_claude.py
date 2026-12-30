"""
AAL-D-005 eval driver — Anthropic Claude. Resume-safe at (case, run);
deterministic scorer; same scorecard shape as the other D-005 drivers.
Plumbing is identical to run_d006_claude.py; only the dataset, prompt and
scorer imports differ.

  export ANTHROPIC_API_KEY=...
  python run_d005_claude.py --model claude-sonnet-5 --runs 3 --temperature 0.0
  python run_d005_claude.py --model claude-opus-5   --runs 3 --thinking --effort high

With thinking enabled the API rejects temperature/top_p, so they are omitted.
The driver tries the adaptive thinking API first and falls back to
enabled+budget_tokens for older models.

Results land in ./eval_out_d005. Run gate_d005.py afterwards.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from aal_retry import FATAL_HINT, is_fatal, is_fatal_http
from aal_telemetry import (Timer, extract_usage, price_for, print_performance,
                           summarize)
from d005_eval_common import (DATASET_DEFAULT, PROMPT_VERSION, SYSTEM_INSTRUCTION,
                              build_prompt, load_cases, strip_json_fences)
from score_d005 import aggregate_d005, score_case_d005

MAX_TOKENS = 16384





def build_client(api_key):
    try:
        from anthropic import Anthropic
    except ImportError:
        sys.exit("anthropic not installed.\n  pip install --break-system-packages anthropic")
    # max_retries=0: this driver runs its own backoff loop (see call_model), so the
    # SDK's default of 2 would retry every transient error twice over and, on a dead
    # credential, sit below our fail-fast guard where it cannot be seen. The driver
    # loop is the only retry layer. Scripts without that loop keep the SDK default.
    #
    # No api_key means "let the SDK resolve the credential itself": it reads
    # ANTHROPIC_API_KEY, then ANTHROPIC_AUTH_TOKEN, then the profile written by
    # `ant auth login` (~/.config/anthropic/). Passing api_key=None explicitly is not
    # guaranteed to fall through to the profile on every SDK version, so omit the
    # argument rather than passing None.
    if api_key:
        return Anthropic(api_key=api_key, max_retries=0)
    return Anthropic(max_retries=0)


# which extended-thinking API this model wants — discovered once, reused
_THINK = {"mode": "adaptive"}   # newer models (Opus 5): adaptive + output_config.effort;
                                # older (Sonnet 4.6-era): enabled + budget_tokens
# Set once if the endpoint rejects temperature/top_p for this model, so the rest of
# the run stops sending them instead of failing a case at a time.
_SAMPLING = {"unsupported": False}



def call_model(client, model, prompt, *, temperature, top_p, thinking, thinking_budget,
               effort, max_tokens=MAX_TOKENS, max_retries=8):
    """Anthropic call, adaptive across both thinking APIs. Opus 5 requires
    thinking.type=adaptive + output_config.effort; older models use
    thinking.type=enabled + budget_tokens. We try adaptive first and fall back."""
    last_err, text = None, ""
    tel = {"latency_s": 0.0, "attempts": 0}
    for attempt in range(max_retries):
        tel["attempts"] = attempt + 1
        kwargs = {"model": model, "max_tokens": max_tokens, "system": SYSTEM_INSTRUCTION,
                  "messages": [{"role": "user", "content": prompt}]}
        if thinking:
            if _THINK["mode"] == "adaptive":
                kwargs["thinking"] = {"type": "adaptive"}
                kwargs["extra_body"] = {"output_config": {"effort": effort}}
            else:
                kwargs["thinking"] = {"type": "enabled", "budget_tokens": thinking_budget}
            # temperature/top_p are not allowed alongside thinking
        else:
            # anthropic 1.4.0 removed temperature and top_p from BOTH
            # Messages.stream() and Messages.create() -- they are not in the typed
            # signature at all, so passing them as keywords raises
            #   TypeError: Messages.stream() got an unexpected keyword argument
            #   'temperature'
            # which made every non-thinking Claude call fail before it left the
            # process, 8 retries deep with backoff, recording an error for each
            # case. Found 5 Dec 2026 while testing the fail-fast change.
            # extra_body is the SDK's escape hatch for params outside the typed
            # surface, so they go there. If the endpoint rejects them for this
            # model, _SAMPLING["unsupported"] is set once and the rest of the run uses
            # provider defaults instead of failing a case at a time.
            body = {}
            if not _SAMPLING["unsupported"]:
                if temperature is not None:
                    body["temperature"] = temperature
                if top_p is not None:
                    body["top_p"] = top_p
            if body:
                kwargs["extra_body"] = {**kwargs.get("extra_body", {}), **body}
        try:
            with Timer() as _t:
                with client.messages.stream(**kwargs) as stream:   # stream: avoids the SDK's
                    final = stream.get_final_message()               # non-streaming 10-min guard
            tel["latency_s"] = round(tel["latency_s"] + _t.elapsed, 4)
            _u = getattr(final, "usage", None)
            if _u is not None:
                tel["prompt_tokens"] = getattr(_u, "input_tokens", None)
                tel["completion_tokens"] = getattr(_u, "output_tokens", None)
                if tel["prompt_tokens"] is not None and tel["completion_tokens"] is not None:
                    tel["total_tokens"] = tel["prompt_tokens"] + tel["completion_tokens"]
            text = "".join(b.text for b in final.content if getattr(b, "type", None) == "text")
            return json.loads(strip_json_fences(text.strip())), tel
        except json.JSONDecodeError as e:
            last_err = f"JSON parse error: {e}; raw={text[:200]!r}"
            print(f"  [retry {attempt+1}/{max_retries}] {last_err}")
        except Exception as e:
            low = str(e).lower()
            if thinking and "enabled" in low and ("not supported" in low or "adaptive" in low):
                _THINK["mode"] = "adaptive"; print("  [adapt] thinking -> adaptive"); continue
            if thinking and ("adaptive" in low or "output_config" in low or "effort" in low) \
                    and ("not supported" in low or "unexpected" in low or "unknown" in low):
                _THINK["mode"] = "enabled"; print("  [adapt] thinking -> enabled+budget"); continue
            if (("temperature" in low or "top_p" in low)
                    and ("unsupported" in low or "not supported" in low
                         or "does not support" in low or "unexpected keyword" in low
                         or "only the default" in low or "unrecognized" in low)
                    and not _SAMPLING["unsupported"]):
                _SAMPLING["unsupported"] = True
                print("  [adapt] endpoint rejects temperature/top_p -> provider defaults")
                continue
            if is_fatal(e):
                last_err = f"FATAL {type(e).__name__}: {e}"
                print(f"  [fatal] {last_err}\n  {FATAL_HINT}")
                return {"_error": last_err, "_fatal": True}, tel
            last_err = f"{type(e).__name__}: {e}"
            print(f"  [retry {attempt+1}/{max_retries}] {last_err}")
        time.sleep(min(2 ** attempt, 60) + attempt * 2)
    return {"_error": last_err}, tel


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=DATASET_DEFAULT)
    ap.add_argument("--model", default="claude-sonnet-4-6")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--out-dir", default="./eval_out_d005")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--sleep", type=float, default=1.0)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--top-p", dest="top_p", type=float, default=None)
    ap.add_argument("--max-tokens", dest="max_tokens", type=int, default=MAX_TOKENS)
    ap.add_argument("--no-temperature", action="store_true")
    ap.add_argument("--thinking-budget", type=int, default=None,
                    help="enable extended thinking (budget used only for older enabled-API models)")
    ap.add_argument("--effort", choices=["low", "medium", "high"], default="high",
                    help="reasoning effort for adaptive-thinking models (e.g. Opus 5)")
    ap.add_argument("--price-in", dest="price_in", type=float, default=None,
                    help="USD per 1M input tokens (list price) for cost reporting")
    ap.add_argument("--price-out", dest="price_out", type=float, default=None,
                    help="USD per 1M output tokens (list price) for cost reporting")
    args = ap.parse_args()

    # An unset ANTHROPIC_API_KEY is not an error: the SDK also resolves the profile
    # written by `ant auth login`. Exiting here would reject a machine that is signed
    # in and has no key at all. build_client falls through to the SDK's own credential
    # resolution, and a genuinely missing or bad credential surfaces as an
    # authentication error on the first call, which the driver already handles.
    api_key = os.environ.get("ANTHROPIC_API_KEY")

    cases = load_cases(args.dataset, limit=args.limit)
    out_dir = Path(args.out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    slug = args.model.replace("/", "_").replace(".", "-")
    results_path = out_dir / f"eval_results_d005_{slug}.json"
    scorecard_path = out_dir / f"scorecard_d005_{slug}.json"

    by_id = {}
    if results_path.exists():
        for rec in json.loads(results_path.read_text()):
            by_id[rec["case_id"]] = rec
        print(f"Resuming: {sum(len(r['runs']) for r in by_id.values())} (case,run) on disk")

    client = build_client(api_key)
    thinking_on = args.thinking_budget is not None
    temp = None if (args.no_temperature or thinking_on) else args.temperature
    for i, case in enumerate(cases, 1):
        cid = case["case_id"]
        rec = by_id.get(cid) or {"case_id": cid, "runs": []}
        while len(rec["runs"]) < args.runs:
            pred, tel = call_model(client, args.model, build_prompt(case), temperature=temp,
                              top_p=args.top_p, thinking=thinking_on,
                              thinking_budget=args.thinking_budget or 4000,
                              effort=args.effort, max_tokens=args.max_tokens)
            cost = price_for(tel, args.price_in, args.price_out)
            if cost is not None:
                tel["cost_usd"] = cost
            rec["runs"].append({"prediction": pred, "score": score_case_d005(case, pred),
                                "telemetry": tel})
            by_id[cid] = rec
            results_path.write_text(json.dumps(list(by_id.values()), indent=2))
            if args.sleep:
                time.sleep(args.sleep)
        errs = sum(1 for r in rec["runs"] if r["score"].get("error"))
        print(f"[{i:>3}/{len(cases)}] {cid}  {'ERR' if errs else 'ok'}")

    records = list(by_id.values())
    sc = aggregate_d005(records, args.runs)
    sc.update({"model": args.model, "provider": "anthropic", "dataset": args.dataset,
               "prompt_version": PROMPT_VERSION,
               "sampling": (f"thinking={_THINK['mode']}, effort={args.effort}" if thinking_on
                            else "provider_default" if temp is None
                            else f"temperature={args.temperature}"
                            + (f", top_p={args.top_p}" if args.top_p is not None else ""))})
    sc["performance"] = summarize(records, price_in=args.price_in, price_out=args.price_out)
    scorecard_path.write_text(json.dumps(sc, indent=2))

    print("\n=== Scorecard ===")
    print(f"Model: {args.model} (anthropic)   Runs: {args.runs}   "
          f"Cases: {sc['n_cases']}   Errors: {sc['n_errors']}")
    for k in ("detection_accuracy", "explained_move_accuracy", "false_break_rate",
              "attribution_category_accuracy", "field_accuracy", "source_accuracy",
              "break_owner_accuracy", "resolution_action_accuracy", "escalation_accuracy",
              "break_amount_accuracy", "value_accuracy", "value_accuracy_printed",
              "value_accuracy_derived", "trap_no_action_accuracy",
              "trap_no_escalation_accuracy", "trap_attributable_pnl_accuracy",
              "fabrication_rate", "misread_rate"):
        v = sc.get(k)
        if v:
            pl = v["pooled"]
            print(f"{k:<32}{pl['accuracy']:.1%}  95% CI [{pl['wilson_95'][0]:.1%}, {pl['wilson_95'][1]:.1%}]")
    print_performance(sc.get("performance"))
    print(f"\nWrote {results_path}\nWrote {scorecard_path}")


if __name__ == "__main__":
    main()
