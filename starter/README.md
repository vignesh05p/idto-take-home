# Starter pack

Everything runs offline. Python 3.11+. Time: must-do core about 6 hours, total about 8, stop at 9 (see `BRIEF.md`).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONDONTWRITEBYTECODE=1

uvicorn provider.mock_provider:app --port 9000                            # terminal 1: mock provider
PROVIDER_URL=http://127.0.0.1:9000 uvicorn service.app:app --port 8000    # terminal 2: current service
PROVIDER_URL=http://127.0.0.1:9000 uvicorn wrapper.app:app --port 8001    # terminal 3: your wrapper, once it exists
pytest                                                                     # tests, no servers needed
```

`requirements.txt` pins the exact versions we tested. On them `pytest` prints a `StarletteDeprecationWarning` about using `httpx` with the test client, and, once your code passes a `timeout` to the test client, one more `StarletteDeprecationWarning` per call saying not to use `timeout` with it. Both are expected and harmless; ignore them.

Try it:

```bash
curl -s localhost:8000/screen -H 'Content-Type: application/json' \
  -H 'X-Org-Id: org_demo' -H 'X-Submission-Id: SUB-1' -d '{"registration_number": "27BRKN2014PC481"}'
curl -s localhost:8000/charge-log -H 'X-Org-Id: org_demo'
curl -s -X POST localhost:9000/_mode/slow
```

## Layout

| Path | What it is |
|---|---|
| `common/envelope.py` | Our standard response envelope and error codes. Reuse it. |
| `provider/mock_provider.py` | Mock of the third-party registry provider. |
| `provider/PROVIDER_DOCS.md` | The provider's partner docs. |
| `service/app.py` | The current integration, live with customers today. |
| `support/ticket.md` | The customer ticket. |
| `support/service.log` | Logs from the current service, Wed 25 Nov evening to Fri 27 Nov. |
| `tests/` | `conftest.py` wires the service and your wrapper to the mock in-process. `helpers.py` checks the envelope. |
| `wrapper/` | Create this. Your new integration (Part 1). |
| `docs/` | Create this. Your documents (Parts 2, 5 and 6). |
