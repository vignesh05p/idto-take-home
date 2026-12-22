<p align="center">
  <img src="assets/banner.png" alt="Is this company real? One dependable answer, from a provider that is sometimes slow, broken or down." width="100%">
</p>

<p align="center">
  <a href="#what-we-did">What we did</a> ·
  <a href="#the-customer-ticket">The ticket</a> ·
  <a href="#how-one-request-works">How it works</a> ·
  <a href="#try-it">Try it</a> ·
  <a href="#documents">Documents</a> ·
  <a href="#not-ready-for-real-customers-yet">Limits</a>
</p>

A lender wants to know whether a borrower's company really exists. It sends us the registration number, we ask a data
provider, and we send back one clear answer. A successful check costs ₹6.00.

The hard part is the provider: it can be slow, broken, too busy or down. This repository handles that **without charging
twice, making a customer wait forever, or putting personal data in a log**.

It is a take-home for a Full Stack Engineer (AI) role. All data is fake, and everything runs offline.

## What we did

<p align="center">
  <img src="assets/overview.png" alt="Customers call the new wrapper or the current service. Both follow the same shared rules and ask one provider." width="100%">
</p>

| Step | Result |
|---|---|
| **1. Built** a new API around the provider | [`wrapper/`](starter/wrapper), with retries, a time limit, repeat protection and a circuit breaker |
| **2. Investigated** a customer's urgent ticket | [The cause of every wrong charge](starter/docs/RCA.md), with log lines as proof, and [a reply to the customer](starter/docs/CUSTOMER_REPLY.md) |
| **3. Fixed** the service the customer uses | [`service/app.py`](starter/service/app.py), with tests that fail on the old code and pass on the new |

## The customer ticket

A customer reported that our API goes down at night, and that 18 businesses had cost them 44 charges.

The service was never down. The provider had changed the format of one company type (LLPs), our code crashed on it, and **we
still charged for the check**. We charged for some provider errors too. The customer's client retried each failure, and each
retry could add another charge.

<p align="center">
  <img src="assets/ticket.png" alt="Friday night, 18 businesses. Old service: 44 charges, 9 correct and 35 wrong. Fixed service: 15 charges, all correct." width="100%">
</p>

Over both days, 43 charges (₹258) were wrong. They include a second customer who had not noticed.

## How one request works

Four steps: **check** the request, **recognise** a repeat, **ask** the provider, then **charge** and answer. Charging comes
last, so a crash can't cost the customer anything.

<details>
<summary><b>Show the full flowchart</b></summary>
<br>
<p align="center">
  <img src="assets/how-it-works.png" alt="Flowchart: check the request, never charge twice, ask the provider, charge and answer. Every early exit is free." width="100%">
</p>
</details>

| What happens | What the customer gets | Charged |
|---|---|---|
| Company found, or no such company | A clear answer | ₹6.00 |
| The same request again, with the same submission id | The same answer | Free |
| The provider is slow or broken | Up to 3 tries in 11 seconds, then a clear error | Free, unless a try works |
| The provider is down | "Unavailable" at once, after 5 failed lookups in a row | Free |
| Wrong input | An error that says what to fix | Free |

## Try it

You need Python 3.11 or newer.

```bash
cd starter
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest                                                                    # 169 tests, no servers needed
```

To see it answer, start the pretend provider and the wrapper, each in its own terminal. Run
`cd starter && source .venv/bin/activate` in each one first.

```bash
uvicorn provider.mock_provider:app --port 9000                            # terminal 1
PROVIDER_URL=http://127.0.0.1:9000 uvicorn wrapper.app:app --port 8001    # terminal 2
```

```bash
curl -s localhost:8001/v1/validate -H 'Content-Type: application/json' \
  -H 'X-Org-Id: org_demo' -H 'X-Submission-Id: S-1' \
  -d '{"registration_number": "27BRKN2014PC481"}'
```

```json
{"status":"success","error_code":null,"message":"Company found.",
 "data":{"registration_number_masked":"27**********481","entity_name":"QUORVIN TEXTILES PRIVATE LIMITED",
         "incorporated_on":"2014-03-17","entity_status":"LIVE"},
 "billed":true}
```

Send it a second time: you get the same answer with `"billed":false`. Then break the provider with
`curl -X POST localhost:9000/_mode/outage` and try a new submission id.

## Documents

| Read this | To find out |
|---|---|
| [**Technical README**](starter/README.md) | Every design decision, test evidence, security and capacity results, time spent |
| [API guide](starter/docs/API.md) | How a customer's developer uses the new API |
| [Investigation report](starter/docs/RCA.md) | What went wrong, who was affected and how it was fixed |
| [Customer reply](starter/docs/CUSTOMER_REPLY.md) | What we would tell the customer |
| [AI use](starter/docs/AI_USE.md) and [stuck log](starter/docs/STUCK_LOG.md) | How AI helped, where it was wrong, and where the work got stuck |
| [The brief](BRIEF.md) | The original assignment |

<details>
<summary><b>Where the code is</b></summary>

```text
starter/
├── wrapper/            the new API
│   ├── app.py          endpoints, retries and charging: start here
│   ├── registry.py     asks the provider, turns any reply into one clear result
│   ├── state.py        charges, submission ids, circuit breaker
│   └── privacy.py      masking and hashing
├── service/app.py      the current service, fixed
├── tests/              169 tests
├── docs/               the documents above
└── common/ provider/ support/     from the starter pack, unchanged
assets/                 the pictures on this page, each as PNG and SVG
```

</details>

## Not ready for real customers yet

- **No login.** The API trusts the `X-Org-Id` header, as the brief defines it. This is the biggest gap.
- **No database.** Charges and submission ids live in memory, so a restart forgets them, and only one copy can run.
- **No request limit per customer.**

The [technical README](starter/README.md#security) explains each one, with a database design.
