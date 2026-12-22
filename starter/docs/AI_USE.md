# How I used AI

I used Claude Code for the whole assignment. It wrote most of the code, tests and documents. I set the direction, questioned
the results and asked for the changes below. The tests and measurements it ran are in the README.

## Two skills, made before the code

A skill is a set of written instructions that Claude Code loads before it works. Before Part 1, I had it write two, and I told
it to use them for the building:

- **`senior-fullstack-engineer`**, how to work: evidence before conclusions, charge only for a success, no personal data in
  logs, a test for every rule.
- **`python-fastapi-backend`**, how to write it: errors, timeouts, retries, repeat protection and tests in FastAPI, with small
  examples that have their own checks.

They set the standard, but they didn't replace checking: several of the mistakes below happened with them in use.

## The prompts that mattered most

1. *"So step one done, right? Please go through, check it again."* Part 1 had 85 passing tests. The second look found three
   gaps: a body that wasn't UTF-8 got the framework's error page, a registration number used as a submission id was logged in
   full, and an odd provider error code crashed the parser.
2. *"All you built in one single file."* The wrapper became four files, each with one job.
3. *"Check function by function … Focus on the privacy because it's a fintech."* This found that a crash printed a full number
   and company name in the server log, and that the hash we sent the provider could be undone by guessing.
4. *"Please recheck one by one as a security engineer … and fix it."* Attacking the running wrapper found five problems. The worst: an
   endless provider reply used 4.9 GB of memory.
5. *"What if the company name is very big?"* Replies of 70,000 characters got past our 64 KB limit.

## Where the AI was wrong or risky

- **It trusted the provider's docs.** Its first plan was to retry a timeout with a new `X-Call-Id`, as they say. Calling the mock
  and reading `/_usage` showed a second bill. We keep the same id.
- **That fix had its own bug.** The provider replays failures too, so a submission that failed once could never succeed. All
  tests passed; it showed up when the AI reviewed its own fix for `/screen`, and a test confirmed it (`52341aa`).
- **A comment claimed something false.** It said an oversized reply "won't parse". My question in prompt 5 led to the test that
  disproved it (`e80efa9`).
- **Its first notes on the ticket blamed the wrong cause.** They tied Friday's 44 charges to missing repeat protection. Rebuilding
  each request from the log showed that every wrong charge came from charging failed checks.

- **Its advice to the customer was too short.** Retries after 1, 5 and 15 minutes end at 21; the log shows up to 24 minutes until
  the next good reply. This came out when I doubted the fix and asked for a full recheck with online research.

## What I did not delegate

- **Publishing.** The AI committed locally; nothing was pushed or made public until I said so.
- **Money and customers.** The refund and the customer email are drafts. A person has to approve and send them.
- **Understanding it.** I had the AI explain the code to me piece by piece, because I must be able to explain and change it.
