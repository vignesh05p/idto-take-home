# Registry validation API

Check whether a company registration number belongs to a real company. You send a number; we return the
company's name, incorporation date and status.

- [Quick start](#quick-start)
- [`POST /v1/validate`](#post-v1validate)
- [Error codes](#error-codes)
- [Submission ids: safe repeats](#submission-ids-safe-repeats)
- [Timeouts and retries](#timeouts-and-retries)
- [Billing](#billing)
- [Privacy](#privacy)

## Quick start

```bash
curl -s http://localhost:8001/v1/validate \
  -H 'Content-Type: application/json' \
  -H 'X-Org-Id: org_demo' \
  -H 'X-Submission-Id: 7f1c9a52-0b1e-4c57-9f0e-3f6f3d1f2a10' \
  -d '{"registration_number": "27BRKN2014PC481", "purpose": "vendor onboarding"}'
```

```json
{
  "status": "success",
  "error_code": null,
  "message": "Company found.",
  "data": {
    "registration_number_masked": "27**********481",
    "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
    "incorporated_on": "2014-03-17",
    "entity_status": "LIVE"
  },
  "billed": true
}
```

**Three things to get right:**

1. Send a new `X-Submission-Id` for each check, and the same one every time you repeat that check. You then never pay
   twice for it.
2. Set your own HTTP timeout to **15 seconds**. We always aim to answer within 11.
3. Decide what to do from `error_code`, not from the `message` text, which may change.

## `POST /v1/validate`

### Headers

| Header | Required | Meaning |
|---|---|---|
| `X-Org-Id` | yes | Your organisation id. |
| `X-Submission-Id` | no, but recommended | Your own id for this check. See [Submission ids](#submission-ids-safe-repeats). |
| `Content-Type` | yes | `application/json` |

Ids can have up to 200 characters. A header that is sent but empty is rejected.

### Body

A JSON object of at most 16 KB.

| Field | Type | Required | Meaning |
|---|---|---|---|
| `registration_number` | string | yes | 15 characters. Spaces around it and lower case are fine. |
| `purpose` | string | no | Free text for your own use. We do not store, log, return or pass it on. |

The number is a 2 digit state code, 4 letter name block, 4 digit year, 2 letter entity type and 3 digit serial:
`27` `BRKN` `2014` `PC` `481`.

### Response

Every response, success or error, has exactly these fields:

| Field | Meaning |
|---|---|
| `status` | `"success"` or `"error"` |
| `error_code` | `null` when the company was found, otherwise a code from the table below |
| `message` | A sentence for people to read |
| `data` | The company when found, otherwise `null` |
| `billed` | `true` only if **this request** was charged |
| `replayed` | Only present, and `true`, when we returned an earlier result again |

`data` holds `registration_number_masked`, `entity_name`, `incorporated_on` (`YYYY-MM-DD`) and `entity_status` (for
example `LIVE` or `STRUCK_OFF`). A struck-off company is still "found": check `entity_status` before you rely on it.

**No such company** is a successful, charged answer:

```json
{"status": "success", "error_code": "NO_MATCH", "message": "No company matches this registration number.",
 "data": null, "billed": true}
```

**An error** is never charged:

```json
{"status": "error", "error_code": "REGISTRY_TIMEOUT", "message": "The registry did not answer in time. Please retry.",
 "data": null, "billed": false}
```

## Error codes

| `error_code` | HTTP | Charged | What happened | What to do |
|---|---|---|---|---|
| `null` | 200 | yes | Company found | Use `data` |
| `NO_MATCH` | 200 | yes | Valid number, but no such company | Do not retry; check the number with your user |
| `MALFORMED_REQUEST` | 400 | no | A header, the body or the number is not valid | Fix the request; do not retry it unchanged |
| `SUBMISSION_CONFLICT` | 409 | no | This submission id was already used with a different body | Use a new id for a new check |
| `REGISTRY_THROTTLED` | 429 | no | The registry is limiting requests | Retry later, more slowly |
| `REGISTRY_FAILURE` | 502 | no | The registry failed, or sent something unusable | Retry later |
| `REGISTRY_DOWN` | 503 | no | The registry is down, so we answered at once without trying | Retry after at least 10 seconds |
| `REGISTRY_TIMEOUT` | 504 | no | No answer from the registry in time | Retry later |

An unknown URL gives 404 and a wrong method 405, in a plain `{"detail": "..."}` body.

## Submission ids: safe repeats

If your connection drops, you cannot know whether a check went through. Send it again with the **same
`X-Submission-Id` and the same body**:

| The first request | Your repeat gets |
|---|---|
| succeeded (`null` or `NO_MATCH`) | the original result, with `"billed": false` and `"replayed": true` |
| failed | a fresh attempt, charged only if it succeeds |
| is still running | the same result, once the first request finishes; one charge in total |

- "Same body" ignores case and surrounding spaces in `registration_number`. Every other field must match exactly; a
  missing `purpose` is not the same as `"purpose": null`. Anything else gets `SUBMISSION_CONFLICT`.
- Ids belong to your organisation. Another customer using the same id never sees your results.
- **Without** a submission id every request is a new check, and every success is charged.
- Results are kept in memory for now, so a restart on our side forgets them. Use ids to make retries safe, not as storage.

## Timeouts and retries

**What we do for you.** If the registry fails briefly, does not answer within 3.5 seconds or sends a broken reply, we
try again: up to 3 attempts within 11 seconds in total. You are charged at most once. We do not retry a throttled
request or a clear answer. When the registry fails five lookups in a row, we stop calling it and return
`REGISTRY_DOWN` at once. We test it again every 10 seconds, so service returns by itself.

**What you should do.** Retry only 429, 502, 503 and 504, always with the same `X-Submission-Id`. We have already
retried within the first seconds, so quick repeats rarely help. Spread them out:

| Retry | Wait before it |
|---|---|
| 1st | 10 seconds |
| 2nd | 1 minute |
| 3rd | 5 minutes |
| 4th | 30 minutes, then flag it for a person |

An outage can last 30 minutes, so shorter waits may not be enough. Add a few random seconds to each wait if you send many checks. A 502 that keeps coming back for one number, while
others work, usually means the registry cannot serve that company: stop retrying it.

## Billing

Each successful check (`null` or `NO_MATCH`) costs **INR 6.00**. Errors and replays are free. `billed` always tells you
whether that request was charged.

`GET /v1/billing` lists your charges, oldest first. It needs `X-Org-Id`; without it you get `MALFORMED_REQUEST`.

```bash
curl -s http://localhost:8001/v1/billing -H 'X-Org-Id: org_demo'
```

```json
{
  "org_id": "org_demo",
  "currency": "INR",
  "total": "12.00",
  "charges": [
    {"submission_id": "s-1", "error_code": null, "amount": "6.00"},
    {"submission_id": null, "error_code": "NO_MATCH", "amount": "6.00"}
  ]
}
```

Money values are strings with two decimals. Read them as decimals, not floating-point numbers.

## Privacy

- We never return the full registration number, and we mask it in our logs.
- **Do not put personal data in `X-Submission-Id`**, such as names, emails, phone or PAN numbers. We log it to help you
  with support questions. A random UUID is ideal.
- Responses are sent with `Cache-Control: no-store`. Please keep them out of shared caches too.
