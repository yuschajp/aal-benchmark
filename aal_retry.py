"""
AAL shared retry policy — which API failures are worth retrying.

Motivation. Every AAL driver wraps its model call in an exponential-backoff
retry loop, which is right for rate limits and transient server errors and
wrong for a bad credential. A 401 does not become a 200 on the eighth attempt:
with `max_retries=8` and `min(2**attempt, 60) + attempt*2` of sleep between
tries, one unusable key costs roughly four minutes per case. On a 250-case
three-run benchmark that is hours of sleeping to learn what the first request
already said.

Found on 5 Dec 2026, when a D-005 smoke test was pointed at an expired
ANTHROPIC_API_KEY and spent eight minutes retrying two cases before it was
stopped.

Usage, in a driver's `except Exception as e:` branch, AFTER the adaptive
param-dropping checks (an "unsupported parameter" error must still be allowed
to adapt and continue):

    if is_fatal(e):
        last_err = f"FATAL {type(e).__name__}: {e}"
        print(f"  [fatal] {last_err}\\n  {FATAL_HINT}")
        return {"_error": last_err, "_fatal": True}, tel

The record keeps the normal `_error` shape, so every scorer still marks the run
as an error rather than scoring it as a wrong answer, and `_fatal` is there for
anything that wants to tell the two apart. Drivers are resume-safe at
(case, run), so fixing the credential and re-running the same command picks up
where it stopped.

Deliberately NOT fatal: 429 (rate limit), 5xx, timeouts, connection resets,
JSON parse failures, and empty completions. Those are what the backoff is for.
"""
from __future__ import annotations

FATAL_HINT = ("Not retrying — fix the credential or quota and re-run "
              "(the driver is resume-safe and will pick up where it stopped).")

# Substrings that mean "this will never succeed on retry". Matched
# case-insensitively against str(err).
_FATAL_MARKERS = (
    "authentication_error", "invalid x-api-key", "invalid api key",
    "api key has expired", "incorrect api key", "no auth credentials",
    "unauthorized", "permission_denied", "insufficient_quota",
    "billing", "credit balance", "account is not active",
    # Credit exhaustion mid-run. OpenRouter answers 402 with "Insufficient
    # credits"; none of the markers above match that wording, so without these
    # a drained account looks retryable and the driver burns max_retries on
    # every remaining call instead of stopping.
    "insufficient credits", "requires more credits", "payment required",
)


def is_fatal(err: Exception) -> bool:
    """True when retrying `err` cannot help: auth, permission, quota, billing."""
    status = getattr(err, "status_code", None) or getattr(err, "code", None)
    if status in (401, 402, 403):
        return True
    low = str(err).lower()
    if any(f"error code: {c}" in low for c in (401, 402, 403)):
        return True
    # 429 is a rate limit, not a dead credential -- never fatal, even though
    # some providers word it like a quota problem.
    if "error code: 429" in low or status == 429:
        return False
    return any(m in low for m in _FATAL_MARKERS)


def is_fatal_http(code: int) -> bool:
    """For stdlib urllib drivers, which carry the status on HTTPError.code."""
    # 402 Payment Required: the account is out of credit. Retrying cannot help,
    # and retrying it 8 times per call across a whole dataset turns a clean stop
    # into hours of doomed requests and a results file full of errors.
    return code in (401, 402, 403)
