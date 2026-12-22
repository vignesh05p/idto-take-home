# Registry validation wrapper: take-home submission

Status: **Part 1 done** (wrapper, billing, submission ids, in-flight wait). Parts 2–6 are in progress; see
[What's left](#whats-left).

## Run it

Python 3.11+ (developed on 3.12). Everything runs offline against the local mock provider.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONDONTWRITEBYTECODE=1

uvicorn provider.mock_provider:app --port 9000                            # terminal 1: mock provider
PROVIDER_URL=http://127.0.0.1:9000 uvicorn service.app:app --port 8000    # terminal 2: current service
PROVIDER_URL=http://127.0.0.1:9000 uvicorn wrapper.app:app --port 8001    # terminal 3: the new wrapper
pytest                                                                     # all tests, no servers needed
```

Try the wrapper:

```bash
curl -s localhost:8001/v1/validate -H 'Content-Type: application/json' -H 'X-Org-Id: org_demo' \
  -H 'X-Submission-Id: S-1' -d '{"registration_number": "27BRKN2014PC481", "purpose": "vendor onboarding"}'
curl -s localhost:8001/v1/billing -H 'X-Org-Id: org_demo'
curl -s -X POST localhost:9000/_mode/outage     # then: normal, slow, ratelimit, malformed, flaky
```

`pytest` prints `StarletteDeprecationWarning`s about `httpx` and `timeout` with the TestClient. They are expected
(see the starter notes) and harmless.

## Layout

| Path | What it is |
|---|---|
| `wrapper/app.py` | The new integration: `POST /v1/validate`, `GET /v1/billing`. |
| `tests/test_wrapper.py` | 87 tests through the API against the in-process mock (plus `httpx.MockTransport` for shapes the mock can't produce). |
| `service/app.py` | The current service (unchanged so far; Part 3). |
| `common/envelope.py`, `provider/`, `support/` | From the starter pack, unchanged. |

## How a validation flows

```
FastAPI checks X-Org-Id and the JSON body ──invalid──▶ 400 MALFORMED_REQUEST (envelope, never a 422)
normalise: strip + uppercase, then format check ──bad──▶ 400, no provider call
X-Submission-Id given? ── replay (same body) ──▶ original result, billed false, replayed true
                       ── conflict (other body) ──▶ 409 SUBMISSION_CONFLICT
                       ── in flight ──▶ wait for it, then replay or try again
one provider call (X-Call-Id, 3.5 s timeout) ──▶ map every reply shape to an error code
success (found / NO_MATCH)? ──▶ build response, then charge INR 6.00, then remember it for replays
```

## Design decisions

**Every error in the envelope.** One `RequestValidationError` handler turns every header and body problem into
`MALFORMED_REQUEST` (missing or empty `X-Org-Id`, missing body, non-JSON, a JSON array, wrong types). A body that
can't even be decoded (not UTF-8) skips that handler and raises a plain `HTTPException(400)`, so a second handler
covers it. FastAPI's own 404/405 are left alone on purpose: an unknown URL is not a malformed request. A last-resort `Exception`
handler returns `REGISTRY_FAILURE` instead of a bare 500 page.

**We charge only for answers we fully understood.** Success means `state: DONE` and either `entity: null`
(`NO_MATCH`) or an entity in one of the two known shapes. The charge is the very last step, after the response is
built, so no error path and no crash can book one. This is the opposite of the current service, which books
charges in a `finally` block.

| Provider reply | Our answer | Charged |
|---|---|---|
| `DONE` + entity (CamelCase companies, snake_case LLPs) | 200, `error_code: null` | yes |
| `DONE` + `entity: null` | 200, `NO_MATCH` | yes |
| `FAILED` `E117` (number rejected) | 400 `MALFORMED_REQUEST` | no |
| HTTP 429, or `FAILED` `E388` | 429 `REGISTRY_THROTTLED` | no |
| `FAILED` `E214` or an unknown code, 5xx, HTML page, truncated JSON, unknown state or entity schema | 502 `REGISTRY_FAILURE` | no |
| No answer within 3.5 s | 504 `REGISTRY_TIMEOUT` | no |
| Connection refused | 502 `REGISTRY_FAILURE` | no |

**Money** is `Decimal`, never float, and is shown as two-decimal strings. The ledger and the submission store
use locks because FastAPI runs sync endpoints in a thread pool.

**Submission ids** are keyed by `(X-Org-Id, X-Submission-Id)`, so two customers can use the same id. Two bodies
are "the same" when the normalised `registration_number` and every other field match exactly. An absent
`purpose` differs from `"purpose": null`, and unknown extra fields count too (`extra="allow"` keeps them for the
comparison). Only successes are remembered. A duplicate that arrives while the first request is still running
waits for it: it replays the success, or makes its own fresh attempt if the first one failed. The endpoint is a
plain `def` so that waiting blocks a worker thread, not the event loop.

**The `X-Call-Id` we send to the provider** is `sha256(org_id, submission_id, normalised number)`, or a random
value when there is no submission id.
- *Why send one at all:* the provider bills every `DONE` lookup it serves under a key it hasn't seen before.
  Without a key, a customer who repeats a submission after a lost answer (a truncated reply, a timeout) would
  cost us a second provider bill. A test shows the repeat is replayed by the provider for free.
- *Why the org is in it:* the provider remembers keys across our whole account, and two of our customers may
  share a submission id.
- *Why the number is in it:* after an error, a customer may reuse a submission id with a different number. The
  mock replays by key alone, so a key without the number would return the *previous* company.
- *Why hashed:* our customers' ids never leave our system.

**Logs** carry event names, org and submission ids, the *masked* number, the provider's HTTP status, latency and
the outcome. They never carry the full number, company or director names, `purpose`, or the provider's raw
body. Tests grep the captured logs for these in the normal, outage, malformed and ratelimit modes. Customers
choose their own submission ids, so an id can contain a registration number: a filter on our logger masks any
full number in every line we write.

## Provider docs vs. what the mock does

I measured each mode with curl and `GET /_usage` before designing around it.

| Docs say | Mock does | What the wrapper does |
|---|---|---|
| Throttling is HTTP 200 + `FAILED` `E388` | HTTP **429** + `E388` + `Retry-After: 3`, and it is billed | Both shapes map to `REGISTRY_THROTTLED` |
| A key is stored only once its answer is delivered; retry a timeout with a **new** key | It stores the key and bills the lookup **before** replying, even when we have timed out | Reuse the same key for the same logical lookup (decides Part 4's retries) |
| (not stated) | It replays by key alone: same key, different `brn` → the first company | The key includes the normalised number |
| One entity shape (CamelCase, `DD/MM/YYYY`) | LLPs come back snake_case with `YYYY-MM-DD` | Both shapes are read; anything else is `REGISTRY_FAILURE` |

One real-server run across every mode had the provider bill us for **7** lookups while customers were charged for
**4**. The difference is throttled, truncated and timed-out calls that the provider still bills. That is why
Part 4's retry policy has to be careful.

## Assumptions

- An empty `X-Org-Id` or `X-Submission-Id` header is malformed (400), not "absent".
- A different body under a submission id that is *still in flight* is a `SUBMISSION_CONFLICT` right away. A
  different body after an *error* is a fresh attempt (errors are not remembered).
- A provider `DONE` reply with no `entity` key is unusable (502, not charged), not a `NO_MATCH`: we don't charge
  for an answer we can't read.
- Unexpected internal errors use `REGISTRY_FAILURE` (502), since the envelope has no 500 code.
- State is in memory per process (the brief's `/screen` does the same). In production the ledger and submission
  store would live in a database, with a unique constraint on `(org_id, submission_id)` and an expiry for old ids.

## Time spent

| Part | Start | End | Notes |
|---|---|---|---|
| Setup, reading the brief, probing the mock | 21 Dec, morning | 17:49 IST | |
| 1 Wrapper | 17:49 IST | 17:56 IST | 6 commits, AI-assisted |

## What's left

- Part 2: RCA of ticket #5823 (`docs/RCA.md`) and the customer reply (`docs/CUSTOMER_REPLY.md`).
- Part 3: fix `service/app.py` with one regression test per root cause, and before/after runs pasted here.
- Part 4: retries within an 11 s total budget, same `X-Call-Id` on every attempt, no retry of billed throttles,
  `REGISTRY_DOWN` circuit breaker.
- Parts 5–6: `docs/AI_USE.md`, `docs/STUCK_LOG.md`, `docs/API.md`.
