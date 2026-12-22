**Subject:** Ticket #5823: your failed checks and extra charges

Hello,

I'm sorry. Our service failed on some checks, and we charged you for failed attempts. Both problems are now fixed.

**What happened**

- On Friday, a fault on our side made LLP checks fail, including SRL-7430.
- On both nights, lookups were also unavailable for ten minutes or more after 2 am. That stopped SRL-7442.
- Most failed attempts were charged, so 18 checks became 44 charges.

**What we did**

- LLP checks work again, and failed checks are no longer charged.
- Repeating a completed check with the same `submission_id` is free.
- We are refunding 40 charges, INR 240: 35 from Friday and 5 from Thursday.

**What to change on your side**

- Keep the same `submission_id` when you retry.
- Wait longer between retries, for example 1, 5 and 30 minutes. Five quick tries all hit the same interruption.
- Please run the failed checks again. SRL-7332 and SRL-7451 are one business, which the register could not return. We are following that up.

We have no nightly maintenance, so you don't need to move your batch. Reply here if anything still fails.

Kind regards,
idto Support
