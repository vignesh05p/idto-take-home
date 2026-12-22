# RCA: failed and overcharged registry checks (ticket #5823)

Service: `service/app.py` v2.9.4, `POST /screen`. Evidence: `support/service.log`, 95 requests from 26 Nov 00:50 to 27 Nov
15:53 (log time). "L133" means line 133 of that log; code lines are those of the original file (commit `8ab107d`).

## Summary

- **The service was not down.** It started once (L1), answered all 95 requests, and the log shows no maintenance.
- On 27 Nov the provider began sending LLP records in a new format. Our code crashed on every one: HTTP 500.
- We booked the charge even when a check crashed or the register reported an error. The customer's client retried each failure
  four times, so one failed check could cost five charges.
- Separately, the provider was unavailable for roughly ten minutes or more after 02:00 on both nights.
- **43 wrong charges, INR 258.00, for two customers.** Fixed and tested; not deployed. The refund needs approval.

## Timeline

| Log time | Event | Evidence |
|---|---|---|
| 26 Nov 02:04:39 to 02:14:04 | Provider answers 503 to two checks, 10 calls. Good replies at 01:57 and 02:26, so it lasted 9 to 29 minutes | L31 to L59 |
| 26 Nov 02:34 | First register error (`E214`): 5 tries, 5 charges | L64 to L83 |
| 26 Nov 14:59:07 | Last LLP reply in the old format (`EntityName`) | L125 |
| 27 Nov 01:03:58 | **First LLP reply in the new format (`entity_name`): first crash** | L133, L139 |
| 27 Nov 02:02:52 to 02:13:31 | Provider answers 503 to two checks, 10 calls. Good replies at 01:55 and 02:27, so it lasted 10 to 31 minutes | L280 to L308 |
| 27 Nov 11:02 and 13:52 | Another customer's LLP checks crash, in the daytime | L488 to L513 |
| 28 Nov 11:40 | Ticket received | `support/ticket.md` |
| 22 Dec | Causes reproduced in tests, then fixed | commits `b3b54f4`, `7689d46` |

## Impact

| Customer, day | Checks | Never succeeded | Calls | Charged | Should be | Wrong | INR |
|---|---|---|---|---|---|---|---|
| org_sorrel, 26 Nov | 16 | 3 | 28 | 18 | 13 | 5 | 30.00 |
| org_sorrel, 27 Nov | 18 | 9 | 54 | **44** | 9 | 35 | 210.00 |
| org_brightferry, 26 Nov | 6 | 0 | 6 | 6 | 6 | 0 | 0.00 |
| org_brightferry, 27 Nov | 7 | 3 | 7 | 7 | 4 | 3 | 18.00 |
| **Total** | 47 | 15 | 95 | 75 | 32 | **43** | **258.00** |

"Should be" is one charge per check that returned HTTP 200. The 43 wrong charges are 32 crashes and 11 register errors.
**org_brightferry has not complained; we should tell them.** We also paid the provider: its docs say it bills every `DONE` reply,
so the 32 crashed calls for 8 checks cost us up to 24 repeat lookups.

org_sorrel's nine failed checks on 27 Nov: six crashes, two during the outage, one register error.

## Root causes

**RC1. We could read only one of the provider's formats.** LLP replies changed from `EntityName` and `DD/MM/YYYY` to `entity_name`
and `YYYY-MM-DD`. `service/app.py:63` reads `entity["EntityName"]`, so it raised `KeyError` (L136 to L139).
All 8 LLP replies up to L125 have the old format, all 32 from L133 have the new one, and all 32 ended in a 500. We had not
deployed, so the change was the provider's; its docs still show only the old format. *Example: SRL-7430, L181 to L225.*

**RC2. We charged for crashes.** `book_charge()` is in a `finally` block (`service/app.py:67-68`), which runs even when the
code above it raises. SRL-7430 was charged five times (L183, L192, L201, L210, L219), each followed by a 500. *32 wrong charges.*

**RC3. We charged for register errors.** `service/app.py:53-54` answers `billed=True` to a `FAILED` reply. *11 wrong charges:*
L64 to L83, L354 to L373, L501 to L504. The provider's note says "Duplicate submission detected", which is misleading: the
first try got it too (L65), and its docs define `E214` as "could not serve this entity".

**RC4. A repeat was a new check.** `X-Submission-Id` was logged but never compared, so each retry was a new lookup and a new
charge. In this log only failed checks were repeated, so with RC2 and RC3 fixed it adds no wrong charge. It would the day
a *successful* answer got lost on its way to the customer.

## Contributing, not caused by our code

- **Provider outages.** The 503s were handled correctly: 502 to the customer, no charge. *Example: SRL-7442, L279 to L293.* It is
  an LLP too, so without the outage it would have hit RC1. **The two examples in the ticket have different causes.**
- **The customer's retries.** Five tries within about six seconds cannot outlast a ten-minute outage, and multiplied RC2 and RC3.
  From the first 503 to the next good reply took 22 and 24 minutes, so we advise retries that span 36.

## Also found: personal data in the log

Every request logged the full registration number, the director's name and the provider's raw reply
(`service/app.py:43-44`, `47-48`). **The existing log files need restricted access or deletion.**

## Fix

| Cause | Change in `service/app.py` | Test in `tests/test_service.py` |
|---|---|---|
| RC1 | Both formats are read; an unknown one is a 502, not a crash. `/screen` still returns `DD/MM/YYYY` | `test_rc1_*`, `test_rc2_*` |
| RC2 | The charge is the last step of a success; `finally` only wakes waiting repeats | `test_rc2_*` |
| RC3 | `FAILED` is `billed: false` and not charged | `test_rc3_*` |
| RC4 | A repeat is replayed for free, also while the first is still running | `test_rc4_*` |
| Logs | Masked number; no name, no reply body | `test_logs_*` |
| Late notice of RC1 | An unknown format is logged as an `ERROR` with `reason=unknown_format`; before, nothing set it apart | `test_the_log_tells_*` |

`test_friday_night_replayed_from_the_log` sends the 27 Nov batch again with the logged provider replies: **44 charges before, 15
after**: the nine that worked, plus the six LLPs, which now succeed. The other three still fail, for free.

The provider timeout went from 45 to 3.5 seconds and covers the whole reply, which may hold at most 64 KB. `/screen` does not retry by itself: that can't bridge ten minutes.

## Before we close the ticket

1. Deploy, and set `HASH_SECRET`. Run one process: submission ids and charges live in memory, so a restart forgets them.
2. Approve the refunds: org_sorrel INR 240.00 (40 charges), org_brightferry INR 18.00 (3).
3. Check the days after 27 Nov: the log ends there, but every LLP check will have failed until the fix is live.
4. Confirm with operations that no nightly maintenance is planned: the reply says so.
5. Then send `CUSTOMER_REPLY.md`, and write to org_brightferry.

## So that it does not happen again

- **Alerts:** any HTTP 500; more charges than successful checks per customer; the first `reason=unknown_format` in the log.
- **A daily test call** per entity type (`PC`, `PB`, `LL`), to notice a format change before customers do.
- **A database** with a unique key on (`org_id`, `submission_id`), so that a repeat stays free after a restart.
- **Ask the provider:** why the format changed without notice, what happens at 02:00, and what `E214` means for the
  number behind SRL-7332 and SRL-7451 (the same one, both nights).
