# Where I got stuck

I worked with Claude Code, so "we" means the two of us. Commit hashes show where each one ended.

## 1. Retrying without paying the provider twice (21 and 22 Dec)

- **Trying to do:** retry a lookup that timed out, without a second provider bill.
- **Tried, in order:**
  1. The docs' advice, a new `X-Call-Id` after a timeout. The mock's `/_usage` went from 1 to 2: billed twice.
  2. The same id again: no second bill. But the same id with another number returned the *first* company.
  3. A hash of customer, submission id and number (`368ddd3`). This worked until 22 Dec, when we saw that the provider also
     replays *failures*: after one register error, that submission could never succeed.
- **Unstuck by:** counting those failures in the hash, so the next try gets a new id. They are never billed (`52341aa`).
- **Next:** ask the provider which is right, the docs or the behaviour. Our choice rests on a mock.

## 2. The size limit that ignored our error format (22 Dec)

- **Trying to do:** refuse bodies over 16 KB with our standard error.
- **Tried, in order:**
  1. FastAPI's `max_body_size`. It refused them, but with a plain "Content Too Large" page.
  2. Our `HTTPException` handler, extended to 413. The page stayed.
  3. Reading Starlette's source: when the size is declared up front, the limit sends its own page and skips our handlers.
- **Unstuck by:** running the limit inside our `guard` middleware, which swaps that page for our error (`a3209db`).
- **Next:** set the same limit at the gateway, so that large bodies never reach Python.

## 3. Which bug caused the 44 charges? (22 Dec)

- **Trying to do:** say how much of Friday's overcharge each bug caused, so that the refund is right.
- **Tried, in order:**
  1. Counting log lines by type. The totals matched the ticket, but our notes then listed four causes without a number for
     each, and gave too much weight to the missing repeat protection.
  2. Rebuilding every request from its log lines, then grouping by submission id.
- **Unstuck by:** that second step: 9 correct charges, 30 crashes, 5 register errors, and none from repeats of a success. It
  also showed that the ticket's two examples failed for different reasons (`docs/RCA.md`).
- **Next:** log one id per request, so that nobody has to rebuild this by hand.
