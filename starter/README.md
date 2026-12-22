# Registry validation: take-home submission

Status: **every Part is done**, including the should-do and bonus items.

| Part | Where |
|---|---|
| 1 and 4: new wrapper | `wrapper/`, [docs/API.md](docs/API.md) for customers (6a) |
| 2: investigation of ticket #5823 | [docs/RCA.md](docs/RCA.md) (6b), [docs/CUSTOMER_REPLY.md](docs/CUSTOMER_REPLY.md) (6c) |
| 3: fixed service | `service/app.py`, [before and after](#the-fixed-service-part-3) |
| 5: logs | [docs/AI_USE.md](docs/AI_USE.md), [docs/STUCK_LOG.md](docs/STUCK_LOG.md) |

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

In production also set `HASH_SECRET` (any long random string); see [Privacy](#privacy). Without it each service makes up
a new one at each start, which is fine for a demo.

When you switch the mock between modes by hand, remember the circuit breaker: after five failed lookups in a row the
wrapper answers `REGISTRY_DOWN` for up to 10 seconds, even once the mock is back to `normal`.

`pytest` prints `StarletteDeprecationWarning`s about `httpx` and `timeout` with the TestClient. They are expected
(see the starter notes) and harmless.

## Layout

| Path | What it is |
|---|---|
| `wrapper/app.py` | The endpoints, the retries and the charge. Start reading at `validate()`. |
| `wrapper/registry.py` | Asks the provider once, within a time and size limit, and turns any reply into one of our outcomes. |
| `wrapper/state.py` | What we remember: the ledger, submission ids and the circuit breaker. |
| `wrapper/privacy.py` | Masking, the log filter and the keyed hash. |
| `docs/API.md` | The guide for a developer at a customer. |
| `tests/test_wrapper.py` | 119 tests through the API against the in-process mock (plus `httpx.MockTransport` for shapes and delays the mock can't produce). |
| `service/app.py` | The current service, fixed (Part 3). The original is in commit `8ab107d`. |
| `tests/test_service.py` | 47 tests for `/screen`, including a replay of the ticket's Friday night from the log. |
| `common/envelope.py`, `provider/`, `support/` | From the starter pack, unchanged. |

## How a validation flows

[The same as a picture](../assets/how-it-works.png).

```
FastAPI checks X-Org-Id and the JSON body ──invalid──▶ 400 MALFORMED_REQUEST (envelope, never a 422)
normalise: strip + uppercase, then format check ──bad──▶ 400, no provider call
X-Submission-Id given? ── replay (same body) ──▶ original result, billed false, replayed true
                       ── conflict (other body) ──▶ 409 SUBMISSION_CONFLICT
                       ── in flight ──▶ wait for it, then replay or try again
circuit breaker open? ──▶ 503 REGISTRY_DOWN, no provider call
up to 3 attempts (same X-Call-Id, 3.5 s each, 11 s in total) ──▶ map every reply shape to an error code
success (found / NO_MATCH)? ──▶ build response, then charge INR 6.00, then remember it for replays
```

## Design decisions

**Every error in the envelope.** One `RequestValidationError` handler turns every header and body problem into
`MALFORMED_REQUEST` (missing or empty `X-Org-Id`, missing body, non-JSON, a JSON array, wrong types). A body that
can't even be decoded (not UTF-8) skips that handler and raises a plain `HTTPException(400)`, so a second handler
covers it. FastAPI's own 404/405 are left alone on purpose: an unknown URL is not a malformed request. A small
middleware (`guard`) turns any unexpected crash into `REGISTRY_FAILURE` instead of a bare 500 page.

**We charge only for answers we fully understood.** Success means `state: DONE` and either `entity: null`
(`NO_MATCH`) or an entity in one of the two known shapes. The charge is the very last step, after the response is
built, so no error path and no crash can book one. This is the opposite of the original `/screen`, which
booked charges in a `finally` block.

| Provider reply | Our answer | Charged |
|---|---|---|
| `DONE` + entity (CamelCase companies, snake_case LLPs) | 200, `error_code: null` | yes |
| `DONE` + `entity: null` | 200, `NO_MATCH` | yes |
| `FAILED` `E117` (number rejected) | 400 `MALFORMED_REQUEST` | no |
| HTTP 429, or `FAILED` `E388` | 429 `REGISTRY_THROTTLED` | no |
| `FAILED` `E214` or an unknown code, 5xx, HTML page, truncated JSON, unknown state or entity schema | 502 `REGISTRY_FAILURE` | no |
| No complete answer in time | 504 `REGISTRY_TIMEOUT` | no |
| Five failed lookups in a row, so we don't call | 503 `REGISTRY_DOWN` | no |
| Connection refused | 502 `REGISTRY_FAILURE` | no |

**Money** is `Decimal`, never float, and is shown as two-decimal strings. The ledger and the submission store
use locks because FastAPI runs sync endpoints in a thread pool.

**Submission ids** are keyed by `(X-Org-Id, X-Submission-Id)`, so two customers can use the same id. Two bodies
are "the same" when the normalised `registration_number` and every other field match exactly. An absent
`purpose` differs from `"purpose": null`, and unknown extra fields count too (`extra="allow"` keeps them for the
comparison). Only successes are remembered. A duplicate that arrives while the first request is still running
waits for it: it replays the success, or makes its own fresh attempt if the first one failed. The endpoint is a
plain `def` so that waiting blocks a worker thread, not the event loop.

**The `X-Call-Id` we send to the provider** is a keyed hash of the org, the submission id and the normalised number, or a
random value when there is no submission id. All attempts of one lookup share it.
- *Why send one at all:* the provider bills every `DONE` lookup it serves under a key it hasn't seen before.
  Without a key, every retry after a lost answer (a truncated reply, a timeout) would cost us another bill.
- *Why the org is in it:* the provider remembers keys across our whole account, and two of our customers may
  share a submission id.
- *Why the number is in it:* after an error, a customer may reuse a submission id with a different number. The
  mock replays by key alone, so a key without the number would return the *previous* company.
- *Why it changes after a `FAILED` answer:* the provider replays that answer for the same key, so the submission could
  never succeed later. `FAILED` is never billed, so a new key costs nothing. The count is kept in `SubmissionStore.refusals`.
- *Why hashed with a secret:* so our customers' ids never leave our system. The provider knows the number and could guess
  ids like `S-1`; with a plain hash it could confirm each guess.

### Reliability (Part 4)

| Provider trouble | Retry? | Why |
|---|---|---|
| 5xx, HTML page, connection refused or reset | yes | Often over in a moment, and not billed |
| Timeout | yes, same `X-Call-Id` | The mock has already billed it; the same id is answered for free |
| Truncated or non-JSON reply | yes, same `X-Call-Id` | Same reason |
| Throttled (429 or `E388`) | **no** | The provider bills every request it throttles, and more traffic makes throttling worse |
| `E117`, `E214`, other 4xx, unknown shapes | no | The same question gets the same answer |

- **Three attempts**, because that is what fits: 3.5 + 0.2 + 3.5 + 0.4 + 3.4 = 11 seconds.
- **The 11 seconds cover the whole request**, including waiting for a duplicate in flight. Otherwise duplicates that
  fail one after another could queue for minutes. So a duplicate whose wait used up the time gets
  `REGISTRY_TIMEOUT`, not a fresh attempt.
- **We time the whole reply ourselves.** httpx's timeout applies to each read, so a provider that drips one byte a
  second would never trigger it. The cut-off can be late by one read. One gap is left: `httpx` has
  [no total timeout](https://github.com/encode/httpx/issues/1450), so *headers* sent one byte at a time can still take longer.
- **No attempt starts with less than 1 second left:** it could fail even against a healthy provider.
- **Circuit breaker:** after five failed lookups in a row (each already retried) we answer `REGISTRY_DOWN` at once, and let
  one lookup through every 10 seconds as a test. It counts lookups, not attempts, so a flaky provider that recovers on
  a retry doesn't trip it. Replays still work while it is open. It is shared by all customers, because they all
  share the one provider.

### Privacy

| Where data could leak | What we do |
|---|---|
| Logs | Event names, ids, the *masked* number, status and timing. Never the full number, a name, `purpose` or the provider's body. A filter on our logger and the server's access log also masks numbers that customers put inside their own ids or a URL. |
| Crash reports | The server would print the exception text, which can hold request data. `guard` logs only its type, file and line. |
| Memory | Submission ids are remembered with a keyed hash of the body, not the number or `purpose`. A stored result holds the masked number and the company's public details. |
| The provider | Gets only the number and a hash. Never `purpose`, the org or the submission id. |
| Caches | Every response has `Cache-Control: no-store`. |
| Error messages | Say what kind of problem it was, never repeat the input. |

### Security

I attacked the running wrapper on 22 Dec, wrote a failing test for each problem, then fixed it.

| Attack | Before | Now |
|---|---|---|
| Provider sends an endless reply | 4.9 GB of memory | Cut off at 64 KB; memory stays near 50 MB |
| Customer sends a 200 MB body | 814 MB of memory | 400 above 16 KB; memory stays near 50 MB |
| Id with fake log fields, line breaks or terminal codes | Written into the log as is | Quoted and escaped; ids have at most 200 characters |
| Registration number put in a URL | In the access log in full | Masked |
| Slow provider and 60 requests from one customer | Others waited 10.6 s even for `/v1/billing` | `/v1/billing` needs no worker thread. Time spent queueing counts in the 11 s, and a request that is already too late never reaches the provider |

SQL injection does not apply: there is no database, shell command or `eval`. `pip-audit` found no known
vulnerabilities in the pinned packages, and `bandit` reported nothing in `wrapper/`.

**Needed before real production, and not built here:**
- **Login.** `X-Org-Id` is trusted as sent, as the brief defines it. An API key must prove who the caller is, or anyone could
  read another customer's billing or spend their money. This is the biggest gap.
- **A request limit per customer**, at the gateway, so that one customer can't use up every worker.
- **HTTPS** in front of the wrapper, and an `https://` `PROVIDER_URL`.

### Capacity and scaling

Measured on a 12-core laptop with the mock (0.04 to 0.25 s per answer), so a guide and not a promise:

| Setup | Requests per second | Typical time |
|---|---|---|
| 1 process, 40 customers at once | about 210 | 0.19 s |
| 1 process, 400 customers at once | about 300 | 1.7 s, mostly queueing |
| 4 processes, 200 customers at once | about 900 | 0.22 s |

Raising the worker threads from 40 to 100 or 200 did not help: Python spends more CPU on each provider call. More
processes do help, but **today the wrapper must run as one process**, because charges and submission ids live in its memory.
Two processes would not see each other's ids and could charge twice.

**The next step is PostgreSQL** (a design, not built):

```sql
CREATE TABLE submissions (
  org_id text, submission_id text,
  fingerprint text NOT NULL,          -- keyed hash, never the number
  result jsonb,                       -- NULL while the lookup is running
  lease_until timestamptz NOT NULL,   -- a crashed process loses its claim
  PRIMARY KEY (org_id, submission_id) -- the database itself refuses a second claim
);
CREATE TABLE charges (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  org_id text NOT NULL, submission_id text, error_code text,
  amount numeric(10,2) NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX one_charge_per_submission ON charges (org_id, submission_id) WHERE submission_id IS NOT NULL;
CREATE INDEX charges_by_org ON charges (org_id, id);  -- the billing query
```

- Claim an id with `INSERT ... ON CONFLICT DO NOTHING`. Save the charge and the result in one transaction.
- Never hold a connection or a transaction open while waiting for the provider; use a small connection pool.
- Always pass values as parameters (`WHERE org_id = $1`), never build SQL from text: that is what stops SQL injection.
- Give the app's database user only the rights it needs: it may add and read charges, never change or delete them.

## Provider docs vs. what the mock does

I measured each mode with curl and `GET /_usage` before designing around it.

| Docs say | Mock does | What the wrapper does |
|---|---|---|
| Throttling is HTTP 200 + `FAILED` `E388` | HTTP **429** + `E388` + `Retry-After: 3`, and it is billed | Both shapes map to `REGISTRY_THROTTLED` |
| A key is stored only once its answer is delivered; retry a timeout with a **new** key | It stores the key and bills the lookup **before** replying, even when we have timed out | Retry with the **same** key: free here, and no worse than a new key if the docs were right |
| (not stated) | It replays by key alone: same key, different `brn` → the first company | The key includes the normalised number |
| (not stated) | It replays `FAILED` answers too, so one submission could never recover from an error | Each `FAILED` answer (never billed) moves that submission on to a new key |
| One entity shape (CamelCase, `DD/MM/YYYY`) | LLPs come back snake_case with `YYYY-MM-DD` | Both shapes are read; anything else is `REGISTRY_FAILURE` |

Real servers, 22 Dec: in slow mode a request and its duplicate both ended in `REGISTRY_TIMEOUT` within 11.0 s; the
provider billed 1 lookup, and repeating the submission later succeeded without a second bill. Thirty simultaneous
requests with one submission id gave 1 charge, 29 replays and 1 provider bill.

## The fixed service (Part 3)

Causes and evidence are in [docs/RCA.md](docs/RCA.md). Decisions:

- **It reuses `wrapper/registry.py`, `state.py` and `privacy.py`,** so both APIs follow one tested copy of the rules for
  provider replies, repeats and masking. The response shape, `DD/MM/YYYY` and `/charge-log` are unchanged.
- **It asks the provider once, with no retries or breaker.** The brief wants those in the wrapper, and `/screen` customers'
  clients already retry. The timeout is 3.5 s instead of 45.
- **`/charge-log` without `X-Org-Id`** now returns the 400 envelope, which the brief accepts.
- **The echoed `registration_number` stays in full,** because `/screen` returns it today. So a remembered result holds it in
  memory; the logs never do.
- Unlike the wrapper, it has no limits on body or id size. I kept this fix to the ticket and the brief's rules.

**Is there a better design?** After the fix I compared it with published practice, and attacked it with 6,000 random requests and
replies: no wrong or double charge, no crash, nothing private in the log.

| Question | Other options | Decision |
|---|---|---|
| When to charge? | Reserve the money first and confirm later; refund failures afterwards | **Charge last, only for a success.** A lookup has nothing to reserve, and there is no failed charge to refund |
| How to make a repeat safe? | A database that saves the charge and the answer [in one transaction](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/) | **Better, and the next step** ([Capacity](#capacity-and-scaling)). Until then a restart forgets ids |
| Which code for a reused id? | The [IETF draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/) suggests 422, and 409 while the first request runs | **409, and wait**, because the brief says so |
| How to read a changing provider? | Pydantic aliases | **One small reader.** With aliases, a record that mixes both field styles would pass unnoticed. Added in this pass: a separate log error for an unknown format |
| How to survive an outage? | More retries on our side; an asynchronous batch API | **Neither yet.** AWS advises to [retry in one place](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/), and the customer already does. A batch API that keeps trying for hours is the best next product for overnight work |

The regression tests, on the original code and then on the fix. To repeat the first run:
`git checkout 8ab107d -- service/app.py`, run it, then `git checkout HEAD -- service/app.py`.

```
$ pytest -q --tb=no -k "rc1 or rc2 or rc3 or rc4 or friday or logs_hold" tests/test_service.py     # original
FFFFFFFFFFFFFFFFF                                                        [100%]
=========================== short test summary info ============================
FAILED tests/test_service.py::test_rc1_llp_is_found_and_keeps_the_screen_date_format
FAILED tests/test_service.py::test_rc2_a_reply_we_cannot_read_is_an_error_and_free[entity0]
FAILED tests/test_service.py::test_rc2_a_reply_we_cannot_read_is_an_error_and_free[entity1]
FAILED tests/test_service.py::test_rc2_a_reply_we_cannot_read_is_an_error_and_free[entity2]
FAILED tests/test_service.py::test_rc2_a_reply_we_cannot_read_is_an_error_and_free[X]
FAILED tests/test_service.py::test_rc2_a_reply_we_cannot_read_is_an_error_and_free[entity4]
FAILED tests/test_service.py::test_rc3_register_error_is_free
FAILED tests/test_service.py::test_friday_night_replayed_from_the_log
FAILED tests/test_service.py::test_rc4_repeats_are_replayed_and_charged_once[27BRKN2014PC481-None]
FAILED tests/test_service.py::test_rc4_repeats_are_replayed_and_charged_once[27BRKN2014PC310-NO_MATCH]
FAILED tests/test_service.py::test_rc4_same_id_with_another_body_is_a_conflict
FAILED tests/test_service.py::test_rc4_duplicate_in_flight_waits_and_is_charged_once
FAILED tests/test_service.py::test_logs_hold_no_number_name_or_provider_body[27BRKN2014PC481]
FAILED tests/test_service.py::test_logs_hold_no_number_name_or_provider_body[33DNBR2017LL219]
FAILED tests/test_service.py::test_logs_hold_no_number_name_or_provider_body[27BRKN2014PC310]
FAILED tests/test_service.py::test_logs_hold_no_number_name_or_provider_body[24VRDL2019PC777]
FAILED tests/test_service.py::test_logs_hold_no_number_name_or_provider_body[27brkn2014pc48]
17 failed, 30 deselected, 1 warning in 2.90s
$ pytest -q --tb=no -k "rc1 or rc2 or rc3 or rc4 or friday or logs_hold" tests/test_service.py     # fixed
.................                                                        [100%]
17 passed, 30 deselected, 1 warning in 2.86s
```

They fail on behaviour. On the original: `assert 44 == 15` charges for Friday's replay, a 500 for an LLP, a charge after a crash,
`billed: true` for a register error, three charges for three simultaneous repeats, and a director's name in the log.
On the original 43 of all 47 tests fail; now all pass. Real servers, 22 Dec: `/screen` gave the
expected answer in every mock mode, `slow` ended in a 504 after 3.5 s, and no number, name or reply body was in the log.

## Assumptions

- An empty `X-Org-Id` or `X-Submission-Id` header is malformed (400), not "absent".
- A different body under a submission id that is *still in flight* is a `SUBMISSION_CONFLICT` right away. A
  different body after an *error* is a fresh attempt (errors are not remembered).
- A provider `DONE` reply with no `entity` key is unusable (502, not charged), not a `NO_MATCH`: we don't charge
  for an answer we can't read.
- Unexpected internal errors use `REGISTRY_FAILURE` (502), since the envelope has no 500 code.
- State is in memory per process (the brief's `/screen` does the same). In production the ledger and submission
  store would live in a database, with a unique constraint on `(org_id, submission_id)`. How long to remember an id is
  a business decision (a repeat after that is charged again), so nothing expires here.

## Time spent

| Part | Start | End | Notes |
|---|---|---|---|
| Setup, reading the brief, probing the mock | 21 Dec, morning | 17:49 IST | |
| 1 Wrapper | 21 Dec, 17:49 IST | 17:56 IST | 6 commits, AI-assisted |
| 4 Reliability, 6a API doc, cleanup | 22 Dec, 15:05 IST | 15:10 IST | AI-assisted |
| Security review and capacity test | 22 Dec, 15:32 IST | 15:39 IST | AI-assisted |
| 2 Investigation, 3 Fix, 5 logs, 6b, 6c | 22 Dec, 17:29 IST | 17:37 IST | AI-assisted |

## What's left

- **Before deploying:** the steps at the end of [docs/RCA.md](docs/RCA.md), including approval of the refunds.
- **Before real production:** login, a database, and a request limit per customer ([Security](#security),
  [Capacity](#capacity-and-scaling)).
- `/screen` could get the wrapper's body and id limits, or its customers could move to `/v1/validate`.
