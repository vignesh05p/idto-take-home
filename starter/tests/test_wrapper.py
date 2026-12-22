"""Part 1: POST /v1/validate and GET /v1/billing, through the API, against the in-process mock provider."""

import hashlib
import json
import logging
import sys
import threading
import time

import httpx
import pytest
from anyio.to_thread import current_default_thread_limiter
from fastapi.testclient import TestClient

from provider import mock_provider
from tests.helpers import assert_envelope

ORG = {"X-Org-Id": "org_demo"}
PC = "27BRKN2014PC481"   # private company, CamelCase reply with DD/MM/YYYY
LLP = "33DNBR2017LL219"  # LLP, snake_case reply with YYYY-MM-DD


def validate(client, reg=PC, headers=ORG, **body):
    return client.post("/v1/validate", json={"registration_number": reg, **body}, headers=headers)


@pytest.fixture
def wrapper_module(wrapper):
    """The freshly reloaded wrapper.app module, for tests that swap the provider client."""
    return sys.modules["wrapper.app"]


@pytest.fixture(autouse=True)
def no_retry_pause(wrapper_module, monkeypatch):
    monkeypatch.setattr(wrapper_module, "RETRY_PAUSE", 0)  # keep the suite fast; test_retry_* cover the pauses


def fake_provider(monkeypatch, module, handler):
    """Replace the provider with `handler(request) -> httpx.Response`; returns the list of requests seen."""
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(module, "http", httpx.Client(transport=httpx.MockTransport(record)))
    return seen


def reply(status=200, body=None, raw=None, **headers):
    content = raw if raw is not None else json.dumps(body).encode()
    return lambda request: httpx.Response(status, content=content, headers=headers)


# ---------------------------------------------------------------- found / no match
def test_found_company(wrapper):
    body = assert_envelope(validate(wrapper), http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number_masked": "27**********481",
                            "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
                            "incorporated_on": "2014-03-17", "entity_status": "LIVE"}


def test_found_llp_with_snake_case_reply_and_messy_input(wrapper):
    body = assert_envelope(validate(wrapper, "  33dnbr2017ll219 "), http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number_masked": "33**********219", "entity_name": "QUORVIN TEXTILES LLP",
                            "incorporated_on": "2017-03-17", "entity_status": "LIVE"}


def test_purpose_is_never_returned(wrapper):
    body = assert_envelope(validate(wrapper, purpose="vendor onboarding"), http_status=200, error_code=None,
                           billed=True)
    assert "vendor onboarding" not in str(body)


# ---------------------------------------------------------------- our input check -> 400
@pytest.mark.parametrize("reg", ["", "27BRKN2014PC48", "27BRKN2014PC4811", "2XBRKN2014PC481", "27BRK12014PC481",
                                 "27BRKN2014P1481", "27BRKN 2014PC481", "27BRKN2014PC481\n27"])
def test_bad_format_is_rejected(wrapper, reg):
    assert_envelope(validate(wrapper, reg), http_status=400, error_code="MALFORMED_REQUEST", billed=False)


@pytest.mark.parametrize("kwargs", [
    pytest.param({"json": {"registration_number": PC}}, id="no X-Org-Id"),
    pytest.param({"json": {"registration_number": PC}, "headers": {"X-Org-Id": ""}}, id="empty X-Org-Id"),
    pytest.param({"headers": ORG}, id="no body"),
    pytest.param({"content": b"{not json", "headers": {**ORG, "Content-Type": "application/json"}}, id="not JSON"),
    pytest.param({"content": b'{"registration_number": "\xff"}',
                  "headers": {**ORG, "Content-Type": "application/json"}}, id="not UTF-8"),
    pytest.param({"json": [PC], "headers": ORG}, id="JSON array"),
    pytest.param({"json": {}, "headers": ORG}, id="no registration_number"),
    pytest.param({"json": {"registration_number": 27}, "headers": ORG}, id="number not a string"),
    pytest.param({"json": {"registration_number": None}, "headers": ORG}, id="null registration_number"),
    pytest.param({"json": {"registration_number": PC, "purpose": 5}, "headers": ORG}, id="purpose not a string"),
])
def test_bad_request_is_400_envelope(wrapper, kwargs):
    assert_envelope(wrapper.post("/v1/validate", **kwargs), http_status=400, error_code="MALFORMED_REQUEST",
                    billed=False)


def test_unknown_url_and_wrong_method_keep_their_own_status(wrapper):
    assert wrapper.get("/v1/nothing-here").status_code == 404
    assert wrapper.get("/v1/validate").status_code == 405


def test_input_check_runs_before_any_provider_call(wrapper, provider):
    validate(wrapper, "27BRKN2014PC48")
    validate(wrapper, PC, headers={})
    assert provider.get("/_usage").json()["billable_calls"] == 0


def test_struck_off_company_is_still_found(wrapper):
    body = assert_envelope(validate(wrapper, "27BRKN2014PB555"), http_status=200, error_code=None, billed=True)
    assert body["data"]["entity_status"] == "STRUCK_OFF" and body["data"]["entity_name"] == "QUORVIN TEXTILES LIMITED"


def test_no_match(wrapper):
    body = assert_envelope(validate(wrapper, "27BRKN2014PC310"), http_status=200, error_code="NO_MATCH", billed=True)
    assert body["data"] is None


def test_provider_rejects_the_number(wrapper):
    # Passes our format check, but the provider refuses state code 00 (E117).
    assert_envelope(validate(wrapper, "00BRKN2014PC481"), http_status=400, error_code="MALFORMED_REQUEST",
                    billed=False)


# ---------------------------------------------------------------- provider misbehaving (real mock modes)
@pytest.mark.parametrize("mode,http_status,error_code", [
    ("ratelimit", 429, "REGISTRY_THROTTLED"),  # HTTP 429 + E388
    ("outage", 502, "REGISTRY_FAILURE"),       # HTTP 503 HTML page
    ("malformed", 502, "REGISTRY_FAILURE"),    # HTTP 200 with truncated JSON
])
def test_provider_modes(wrapper, provider, mode, http_status, error_code):
    provider.post(f"/_mode/{mode}")
    assert_envelope(validate(wrapper), http_status=http_status, error_code=error_code, billed=False)


def test_provider_cannot_serve_entity(wrapper):
    # Serial 777 -> FAILED E214.
    assert_envelope(validate(wrapper, "27BRKN2014PC777"), http_status=502, error_code="REGISTRY_FAILURE", billed=False)


# ---------------------------------------------------------------- shapes the mock modes don't produce
@pytest.mark.parametrize("handler,http_status,error_code", [
    pytest.param(reply(body={"state": "FAILED", "code": "E388", "note": "Too many requests"}, **{"Retry-After": "3"}),
                 429, "REGISTRY_THROTTLED", id="documented throttle: 200 + E388"),
    pytest.param(reply(502, {"error": "bad gateway"}), 502, "REGISTRY_FAILURE", id="502 JSON"),
    pytest.param(reply(401, {"error": "unauthorised"}), 502, "REGISTRY_FAILURE", id="other 4xx"),
    pytest.param(reply(body={"state": "FAILED", "code": "E999"}), 502, "REGISTRY_FAILURE", id="unknown FAILED code"),
    pytest.param(reply(body={"state": "PENDING"}), 502, "REGISTRY_FAILURE", id="unknown state"),
    pytest.param(reply(body={"state": "DONE"}), 502, "REGISTRY_FAILURE", id="DONE without entity key"),
    pytest.param(reply(body=["DONE"]), 502, "REGISTRY_FAILURE", id="JSON but not an object"),
    pytest.param(reply(raw=b""), 502, "REGISTRY_FAILURE", id="empty body"),
    pytest.param(reply(body={"state": "DONE", "entity": {"name": "X"}}), 502, "REGISTRY_FAILURE",
                 id="unknown entity schema"),
    pytest.param(reply(body={"state": "DONE", "entity": "QUORVIN"}), 502, "REGISTRY_FAILURE", id="entity not object"),
    pytest.param(reply(body={"state": "DONE", "entity": {"EntityName": "X", "IncorpDate": "2014/03/17",
                                                         "EntityStatus": "LIVE"}}),
                 502, "REGISTRY_FAILURE", id="unknown date format"),
    pytest.param(reply(body={"state": "DONE", "entity": {"EntityName": None, "IncorpDate": "17/03/2014",
                                                         "EntityStatus": "LIVE"}}),
                 502, "REGISTRY_FAILURE", id="null entity name"),
])
def test_unusable_provider_replies(wrapper, wrapper_module, monkeypatch, handler, http_status, error_code):
    fake_provider(monkeypatch, wrapper_module, handler)
    assert_envelope(validate(wrapper), http_status=http_status, error_code=error_code, billed=False)


def test_odd_failed_code_is_mapped_not_crashed(wrapper, wrapper_module, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    fake_provider(monkeypatch, wrapper_module, reply(body={"state": "FAILED", "code": ["E388"]}))
    assert_envelope(validate(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert "unexpected_error" not in caplog.text  # handled by map_reply, not by the safety net


def test_provider_unreachable(wrapper, wrapper_module, monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)
    fake_provider(monkeypatch, wrapper_module, refuse)
    assert_envelope(validate(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)


def test_provider_timeout(wrapper, wrapper_module, monkeypatch):
    def stall(request):
        raise httpx.ReadTimeout("no answer", request=request)
    fake_provider(monkeypatch, wrapper_module, stall)
    assert_envelope(validate(wrapper), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)


def test_unexpected_bug_returns_the_envelope_and_leaks_nothing(wrapper_module, wrapper, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    def boom(*args):
        raise RuntimeError(f"bug while handling {PC} for QUORVIN")
    monkeypatch.setattr(wrapper_module, "lookup", boom)
    # raise_server_exceptions=True: an exception that got past us, into the server's own log, would fail this test.
    with TestClient(wrapper_module.app, raise_server_exceptions=True) as strict:
        assert_envelope(validate(strict), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert "unexpected_error type=RuntimeError at=test_wrapper.py" in caplog.text  # enough to find the bug
    assert PC not in caplog.text and "QUORVIN" not in caplog.text


def test_responses_are_never_cached(wrapper):
    assert validate(wrapper).headers["Cache-Control"] == "no-store"
    assert wrapper.get("/v1/billing", headers=ORG).headers["Cache-Control"] == "no-store"


def test_provider_gets_only_the_number(wrapper, wrapper_module, monkeypatch):
    seen = fake_provider(monkeypatch, wrapper_module, reply(body={"state": "DONE", "entity": None}))
    validate(wrapper, " 27brkn2014pc481", purpose="vendor onboarding")
    assert json.loads(seen[0].content) == {"brn": PC}  # normalised; purpose never leaves our system


# ---------------------------------------------------------------- billing
def charges(client, org="org_demo"):
    return client.get("/v1/billing", headers={"X-Org-Id": org}).json()


def test_billing_statement_exact_shape(wrapper):
    validate(wrapper, headers={**ORG, "X-Submission-Id": "s-1"})
    validate(wrapper, "27BRKN2014PC310")
    assert charges(wrapper) == {"org_id": "org_demo", "currency": "INR", "total": "12.00",
                                "charges": [{"submission_id": "s-1", "error_code": None, "amount": "6.00"},
                                            {"submission_id": None, "error_code": "NO_MATCH", "amount": "6.00"}]}


def test_billing_with_no_charges(wrapper):
    assert charges(wrapper, "org_new") == {"org_id": "org_new", "currency": "INR", "total": "0.00", "charges": []}


def test_billing_is_per_org(wrapper):
    validate(wrapper, headers={"X-Org-Id": "org_a"})
    assert charges(wrapper, "org_b")["charges"] == [] and charges(wrapper, "org_a")["total"] == "6.00"


@pytest.mark.parametrize("headers", [{}, {"X-Org-Id": ""}])
def test_billing_requires_org(wrapper, headers):
    assert_envelope(wrapper.get("/v1/billing", headers=headers), http_status=400, error_code="MALFORMED_REQUEST",
                    billed=False)


def test_money_adds_up_exactly(wrapper, wrapper_module, monkeypatch):
    fake_provider(monkeypatch, wrapper_module, reply(body={"state": "DONE", "entity": None}))  # instant replies
    for _ in range(10):  # 10 x 6.00 = 60.00 exactly: Decimal, never float
        validate(wrapper)
    assert charges(wrapper)["total"] == "60.00"


@pytest.mark.parametrize("setup", [
    pytest.param(lambda p: p.post("/_mode/ratelimit"), id="throttled"),
    pytest.param(lambda p: p.post("/_mode/outage"), id="outage"),
    pytest.param(lambda p: p.post("/_mode/malformed"), id="truncated reply"),
])
def test_errors_are_never_charged(wrapper, provider, setup):
    setup(provider)
    validate(wrapper)
    validate(wrapper, "27BRKN2014PC777")  # E214
    validate(wrapper, "00BRKN2014PC481")  # E117
    validate(wrapper, "BAD")              # our input check
    assert charges(wrapper)["charges"] == []


def test_unexpected_bug_after_lookup_is_not_charged(wrapper, wrapper_module, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("bug while building the response")
    monkeypatch.setattr(wrapper_module, "envelope", boom)
    assert wrapper.post("/v1/validate", json={"registration_number": PC}, headers=ORG).status_code >= 500
    assert charges(wrapper)["charges"] == []


# ---------------------------------------------------------------- submission ids
SUB = {**ORG, "X-Submission-Id": "s-1"}


def usage(provider):
    return provider.get("/_usage").json()["billable_calls"]  # lookups the provider billed us for


@pytest.mark.parametrize("reg,error_code", [(PC, None), ("27BRKN2014PC310", "NO_MATCH")])
def test_repeat_is_replayed_not_charged(wrapper, provider, reg, error_code):
    first = assert_envelope(validate(wrapper, reg, SUB, purpose="kyc"), http_status=200, error_code=error_code,
                            billed=True)
    again = assert_envelope(validate(wrapper, f"  {reg.lower()} ", SUB, purpose="kyc"), http_status=200,
                            error_code=error_code, billed=False, replayed=True)
    assert {**first, "billed": False, "replayed": True} == again
    assert len(charges(wrapper)["charges"]) == 1 and usage(provider) == 1


@pytest.mark.parametrize("second", [
    pytest.param({"reg": LLP, "purpose": "kyc"}, id="other number"),
    pytest.param({"reg": PC, "purpose": "audit"}, id="other purpose"),
    pytest.param({"reg": PC}, id="purpose left out"),
    pytest.param({"reg": PC, "purpose": None}, id="purpose null"),
    pytest.param({"reg": PC, "purpose": "kyc", "extra": 1}, id="extra field"),
])
def test_same_id_other_body_is_a_conflict(wrapper, second):
    validate(wrapper, PC, SUB, purpose="kyc")
    assert_envelope(validate(wrapper, second.pop("reg"), SUB, **second), http_status=409,
                    error_code="SUBMISSION_CONFLICT", billed=False)
    assert len(charges(wrapper)["charges"]) == 1
    assert_envelope(validate(wrapper, PC, SUB, purpose="kyc"), http_status=200, error_code=None, billed=False,
                    replayed=True)  # the original is still replayable after a conflict


def test_errors_are_not_remembered(wrapper, provider):
    provider.post("/_mode/outage")
    assert_envelope(validate(wrapper, headers=SUB), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    provider.post("/_mode/normal")
    assert_envelope(validate(wrapper, headers=SUB), http_status=200, error_code=None, billed=True)
    assert_envelope(validate(wrapper, headers=SUB), http_status=200, error_code=None, billed=False, replayed=True)


def test_error_then_other_body_is_a_fresh_attempt_not_a_conflict(wrapper):
    validate(wrapper, "27BRKN2014PC777", SUB)  # E214, not remembered
    assert_envelope(validate(wrapper, PC, SUB), http_status=200, error_code=None, billed=True)


@pytest.mark.parametrize("bad", [
    pytest.param({"json": {"registration_number": "BAD"}, "headers": SUB}, id="bad number"),
    pytest.param({"json": {"registration_number": PC}, "headers": {"X-Submission-Id": "s-1"}}, id="no X-Org-Id"),
    pytest.param({"content": b"{", "headers": {**SUB, "Content-Type": "application/json"}}, id="not JSON"),
])
def test_request_checks_run_before_the_submission_lookup(wrapper, bad):
    validate(wrapper, headers=SUB)
    assert_envelope(wrapper.post("/v1/validate", **bad), http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_empty_submission_id_is_rejected(wrapper):
    assert_envelope(validate(wrapper, headers={**ORG, "X-Submission-Id": ""}), http_status=400,
                    error_code="MALFORMED_REQUEST", billed=False)


def test_submission_ids_are_per_org(wrapper):
    assert_envelope(validate(wrapper, PC, {"X-Org-Id": "org_a", "X-Submission-Id": "s-1"}), http_status=200,
                    error_code=None, billed=True)
    assert_envelope(validate(wrapper, LLP, {"X-Org-Id": "org_b", "X-Submission-Id": "s-1"}), http_status=200,
                    error_code=None, billed=True)
    assert charges(wrapper, "org_a")["total"] == charges(wrapper, "org_b")["total"] == "6.00"


def test_without_submission_id_every_call_is_new(wrapper):
    validate(wrapper)
    assert_envelope(validate(wrapper), http_status=200, error_code=None, billed=True)
    assert charges(wrapper)["total"] == "12.00"


# ---------------------------------------------------------------- same submission id while the first is in flight
def run_in_parallel(client, count, **request):
    """Start the first request, give it time to reach the provider, then send the duplicates."""
    results = [None] * count

    def call(index):
        results[index] = client.post("/v1/validate", **request)

    threads = [threading.Thread(target=call, args=(i,)) for i in range(count)]
    threads[0].start()
    time.sleep(0.2)
    for thread in threads[1:]:
        thread.start()
    return threads, results


def gated_provider(monkeypatch, module, replies):
    """Fake provider whose first call blocks until the gate opens; `replies` are served in order."""
    gate, answers = threading.Event(), iter(replies)

    def handler(request):
        if not gate.is_set():
            gate.wait(5)
        return next(answers)(request)

    return gate, fake_provider(monkeypatch, module, handler)


def test_duplicate_in_flight_waits_and_is_replayed(wrapper, wrapper_module, monkeypatch):
    found = {"state": "DONE", "entity": {"EntityName": "N", "IncorpDate": "17/03/2014", "EntityStatus": "LIVE"}}
    gate, seen = gated_provider(monkeypatch, wrapper_module, [reply(body=found)])
    threads, results = run_in_parallel(wrapper, 3, json={"registration_number": PC}, headers=SUB)
    time.sleep(0.2)
    assert all(thread.is_alive() for thread in threads)  # the duplicates are waiting, not calling the provider
    gate.set()
    for thread in threads:
        thread.join(5)
    bodies = [r.json() for r in results]
    assert len(seen) == 1 and len(charges(wrapper)["charges"]) == 1
    assert sorted(b["billed"] for b in bodies) == [False, False, True]
    assert sum(b.get("replayed", False) for b in bodies) == 2


def test_duplicate_in_flight_retries_when_the_first_fails(wrapper, wrapper_module, monkeypatch):
    gate, seen = gated_provider(monkeypatch, wrapper_module,
                                [reply(404, raw=b"not retried"), reply(body={"state": "DONE", "entity": None})])
    threads, results = run_in_parallel(wrapper, 2, json={"registration_number": PC}, headers=SUB)
    gate.set()
    for thread in threads:
        thread.join(5)
    assert_envelope(results[0], http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert_envelope(results[1], http_status=200, error_code="NO_MATCH", billed=True)
    assert len(seen) == 2


def test_other_body_while_in_flight_is_a_conflict_at_once(wrapper, wrapper_module, monkeypatch):
    gate, _ = gated_provider(monkeypatch, wrapper_module, [reply(body={"state": "DONE", "entity": None})])
    threads, _results = run_in_parallel(wrapper, 1, json={"registration_number": PC}, headers=SUB)
    assert_envelope(validate(wrapper, LLP, SUB), http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)
    gate.set()
    threads[0].join(5)


def test_a_crash_in_the_first_request_does_not_strand_the_waiters(wrapper, wrapper_module, monkeypatch):
    real_lookup, started, calls = wrapper_module.lookup, threading.Event(), []

    def crash_first(reg, call_id, deadline):
        calls.append(reg)
        if len(calls) == 1:
            started.set()
            time.sleep(0.4)  # let the duplicate start waiting
            raise RuntimeError("bug")
        return real_lookup(reg, call_id, deadline)

    monkeypatch.setattr(wrapper_module, "lookup", crash_first)
    threads, results = run_in_parallel(wrapper, 2, json={"registration_number": PC}, headers=SUB)
    for thread in threads:
        thread.join(5)
    assert_envelope(results[0], http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert_envelope(results[1], http_status=200, error_code=None, billed=True)


# ---------------------------------------------------------------- X-Call-Id: the provider never bills us twice
def sent_call_ids(monkeypatch, module, client, requests):
    """Send each (number, org, submission id) to a provider that always fails, so every request reaches it once
    (failures are not replayed, a 404 is not retried), and return the X-Call-Id of each provider call."""
    seen = fake_provider(monkeypatch, module, reply(404, raw=b"nope"))
    for reg, org, submission_id in requests:
        headers = {"X-Org-Id": org} | ({"X-Submission-Id": submission_id} if submission_id else {})
        validate(client, reg, headers)
    return [request.headers["X-Call-Id"] for request in seen]


def test_call_id_is_the_same_for_the_same_lookup(wrapper, wrapper_module, monkeypatch):
    first, repeat = sent_call_ids(monkeypatch, wrapper_module, wrapper, [(PC, "org_a", "s-1"), (PC, "org_a", "s-1")])
    assert first == repeat


def test_call_id_differs_per_org_number_and_submission(wrapper, wrapper_module, monkeypatch):
    ids = sent_call_ids(monkeypatch, wrapper_module, wrapper,
                        [(PC, "org_a", "s-1"), (PC, "org_b", "s-1"), (LLP, "org_a", "s-1"), (PC, "org_a", "s-2")])
    assert len(set(ids)) == 4


def test_call_id_is_random_without_a_submission_id(wrapper, wrapper_module, monkeypatch):
    first, second = sent_call_ids(monkeypatch, wrapper_module, wrapper, [(PC, "org_a", None), (PC, "org_a", None)])
    assert first != second


def test_call_id_does_not_leak_our_customers_ids(wrapper, wrapper_module, monkeypatch):
    [call_id] = sent_call_ids(monkeypatch, wrapper_module, wrapper, [(PC, "org_sorrel", "SRL-7430")])
    assert len(call_id) == 64 and not {"org_sorrel", "SRL-7430", PC} & {call_id}
    assert "SRL" not in call_id and "sorrel" not in call_id


def test_call_id_cannot_be_guessed_without_our_secret(wrapper, wrapper_module, monkeypatch):
    # The provider knows the number and could try likely ids; a plain hash of them must not match.
    [call_id] = sent_call_ids(monkeypatch, wrapper_module, wrapper, [(PC, "org_a", "s-1")])
    guess = json.dumps(["org_a", "s-1", PC]).encode()
    assert call_id != hashlib.sha256(guess).hexdigest()


def test_repeat_after_a_lost_answer_is_not_billed_twice_by_the_provider(wrapper, provider):
    # The provider serves and bills the lookup, but its reply arrives truncated: we return an error, no charge.
    provider.post("/_mode/malformed")
    assert_envelope(validate(wrapper, headers=SUB), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert usage(provider) == 1
    # The customer repeats the submission: same X-Call-Id, so the provider replays its answer for free.
    provider.post("/_mode/normal")
    assert_envelope(validate(wrapper, headers=SUB), http_status=200, error_code=None, billed=True)
    assert usage(provider) == 1 and charges(wrapper)["total"] == "6.00"


# ---------------------------------------------------------------- logs never hold personal data
@pytest.mark.parametrize("mode", ["normal", "outage", "malformed", "ratelimit"])
def test_logs_hold_no_full_number_names_or_provider_body(wrapper, provider, caplog, mode):
    caplog.set_level(logging.DEBUG)
    provider.post(f"/_mode/{mode}")
    validate(wrapper, PC, SUB, purpose="vendor onboarding for TANVI MARKANDE")
    validate(wrapper, LLP, ORG)
    validate(wrapper, "27BRKN2014PC48", ORG)  # rejected by our input check
    logs = caplog.text
    assert "provider_reply" in logs  # the test really captured our logs
    for secret in (PC, LLP, "27BRKN2014PC48", "QUORVIN", "TANVI", "vendor onboarding",
                   "HaldenCorporateData", "Please try again shortly", "HCD-"):  # last 3: provider bodies
        assert secret not in logs, secret


@pytest.mark.parametrize("submission_id", [PC, f"kyc-{PC.lower()}-1"])
def test_logs_mask_a_number_used_as_a_submission_id(wrapper, caplog, submission_id):
    caplog.set_level(logging.DEBUG)
    headers = {**ORG, "X-Submission-Id": submission_id}
    validate(wrapper, PC, headers)   # charged
    validate(wrapper, PC, headers)   # replayed
    validate(wrapper, LLP, headers)  # conflict
    validate(wrapper, "BAD", headers)
    assert "charge_booked" in caplog.text and PC not in caplog.text.upper()
    assert charges(wrapper)["charges"][0]["submission_id"] == submission_id  # only the logs are masked


def test_memory_keeps_no_full_number_or_purpose(wrapper, wrapper_module):
    validate(wrapper, PC, SUB, purpose="vendor onboarding for TANVI MARKANDE")
    remembered = str(vars(wrapper_module.SUBMISSIONS)) + str(vars(wrapper_module.LEDGER))
    assert "s-1" in remembered and PC not in remembered and "TANVI" not in remembered


# ---------------------------------------------------------------- Part 4: timeouts, budget, retries
class FakeClock:
    """Stands in for the `time` module: sleeping and slow replies move the clock, so tests never really wait."""

    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(wrapper_module, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(wrapper_module, "time", clock)
    monkeypatch.setattr(sys.modules["wrapper.state"], "time", clock)
    monkeypatch.setattr(sys.modules["wrapper.registry"], "time", clock)
    monkeypatch.setattr(wrapper_module, "RETRY_PAUSE", 0.2)
    return clock


def stalling(clock):
    """A provider that never answers: each call uses up exactly the timeout it was given."""
    def handler(request):
        clock.now += request.extensions["timeout"]["read"]
        raise httpx.ReadTimeout("no answer", request=request)
    return handler


def in_order(*replies):
    answers = iter(replies)
    return lambda request: next(answers)(request)


NO_MATCH = reply(body={"state": "DONE", "entity": None})


def test_retry_after_a_temporary_failure_succeeds_and_charges_once(wrapper, wrapper_module, monkeypatch, clock):
    seen = fake_provider(monkeypatch, wrapper_module, in_order(reply(502, raw=b"bad"), reply(raw=b'{"sta'), NO_MATCH))
    assert_envelope(validate(wrapper), http_status=200, error_code="NO_MATCH", billed=True)
    assert len(seen) == 3 and clock.sleeps == [0.2, 0.4] and len(charges(wrapper)["charges"]) == 1
    # No submission id here, and still one id for all attempts: the provider bills one lookup, not three.
    assert len({request.headers["X-Call-Id"] for request in seen}) == 1


@pytest.mark.parametrize("handler", [
    pytest.param(reply(429, {"state": "FAILED", "code": "E388"}), id="throttled 429: every try is billed"),
    pytest.param(reply(body={"state": "FAILED", "code": "E388"}), id="throttled 200: every try is billed"),
    pytest.param(reply(body={"state": "FAILED", "code": "E117"}), id="number rejected"),
    pytest.param(reply(body={"state": "FAILED", "code": "E214"}), id="entity cannot be served"),
    pytest.param(reply(401, raw=b"no"), id="other 4xx"),
    pytest.param(reply(body={"state": "DONE", "entity": {"x": 1}}), id="unknown entity shape"),
    pytest.param(NO_MATCH, id="success"),
])
def test_retry_never_happens_when_it_costs_or_cannot_help(wrapper, wrapper_module, monkeypatch, handler):
    seen = fake_provider(monkeypatch, wrapper_module, handler)
    validate(wrapper)
    assert len(seen) == 1


def test_silent_provider_is_given_up_after_the_total_budget(wrapper, wrapper_module, monkeypatch, clock):
    start, seen = clock.now, fake_provider(monkeypatch, wrapper_module, stalling(clock))
    assert_envelope(validate(wrapper), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert [round(r.extensions["timeout"]["read"], 1) for r in seen] == [3.5, 3.5, 3.4]
    assert round(clock.now - start, 6) == 11.0 and charges(wrapper)["charges"] == []


def test_reply_that_drips_in_slowly_is_cut_off(wrapper, wrapper_module, monkeypatch, clock):
    def drip():
        for _ in range(60):  # one byte a second: no single read is ever slow
            clock.now += 1
            yield b" "
    start = clock.now
    fake_provider(monkeypatch, wrapper_module, lambda request: httpx.Response(200, content=drip()))
    assert_envelope(validate(wrapper), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert clock.now - start <= 12  # the budget, plus at most the one read in progress


def test_no_attempt_without_time_for_a_fair_one(wrapper, wrapper_module, monkeypatch, clock):
    seen = fake_provider(monkeypatch, wrapper_module, stalling(clock))
    monkeypatch.setattr(wrapper_module, "TOTAL_BUDGET", 4.0)  # after one attempt and a pause, 0.3 s are left
    assert_envelope(validate(wrapper), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert len(seen) == 1


def test_waiting_for_a_duplicate_in_flight_counts_against_the_budget(wrapper, wrapper_module, monkeypatch):
    gate, seen = gated_provider(monkeypatch, wrapper_module, [NO_MATCH])
    threads, results = run_in_parallel(wrapper, 1, json={"registration_number": PC}, headers=SUB)
    monkeypatch.setattr(wrapper_module, "TOTAL_BUDGET", 0.3)  # for the duplicate only: the first is already running
    assert_envelope(validate(wrapper, PC, SUB), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    gate.set()
    threads[0].join(5)
    assert_envelope(results[0], http_status=200, error_code="NO_MATCH", billed=True)
    assert len(seen) == 1 and len(charges(wrapper)["charges"]) == 1


def test_retry_of_a_truncated_reply_is_billed_once_by_the_provider(wrapper, provider):
    provider.post("/_mode/malformed")  # the mock bills the lookup, then cuts its reply short, every time
    assert_envelope(validate(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert usage(provider) == 1  # three attempts, one bill


# ---------------------------------------------------------------- Part 4 bonus: fail fast when the provider is down
def break_provider(client, monkeypatch, module):
    """Five failed lookups in a row; returns the provider calls seen, for counting further ones."""
    seen = fake_provider(monkeypatch, module, reply(503, raw=b"<html>down</html>"))
    for _ in range(5):
        assert_envelope(validate(client), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    seen.clear()
    return seen


def test_breaker_answers_at_once_without_calling_the_provider(wrapper, wrapper_module, monkeypatch, clock):
    seen = break_provider(wrapper, monkeypatch, wrapper_module)
    start = clock.now
    assert_envelope(validate(wrapper), http_status=503, error_code="REGISTRY_DOWN", billed=False)
    assert seen == [] and clock.now == start and charges(wrapper)["charges"] == []


def test_breaker_closes_after_one_successful_test(wrapper, wrapper_module, monkeypatch, clock):
    break_provider(wrapper, monkeypatch, wrapper_module)
    clock.now += 10
    fake_provider(monkeypatch, wrapper_module, NO_MATCH)
    for _ in range(2):
        assert_envelope(validate(wrapper), http_status=200, error_code="NO_MATCH", billed=True)


def test_breaker_stays_open_when_the_test_fails(wrapper, wrapper_module, monkeypatch, clock):
    seen = break_provider(wrapper, monkeypatch, wrapper_module)
    clock.now += 10
    assert_envelope(validate(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    seen.clear()
    assert_envelope(validate(wrapper), http_status=503, error_code="REGISTRY_DOWN", billed=False)
    assert seen == []


def test_breaker_lets_only_one_request_test_the_provider(wrapper, wrapper_module, monkeypatch, clock):
    break_provider(wrapper, monkeypatch, wrapper_module)
    clock.now += 10
    gate, seen = gated_provider(monkeypatch, wrapper_module, [NO_MATCH])
    threads, results = run_in_parallel(wrapper, 1, json={"registration_number": PC}, headers=ORG)
    assert_envelope(validate(wrapper, LLP), http_status=503, error_code="REGISTRY_DOWN", billed=False)
    gate.set()
    threads[0].join(5)
    assert_envelope(results[0], http_status=200, error_code="NO_MATCH", billed=True)
    assert len(seen) == 1


def test_breaker_ignores_failures_that_are_not_in_a_row(wrapper, wrapper_module, monkeypatch):
    for _ in range(2):  # a rejected number is a clear answer: the provider is up
        fake_provider(monkeypatch, wrapper_module, reply(503, raw=b"down"))
        for _ in range(4):
            validate(wrapper)
        fake_provider(monkeypatch, wrapper_module, reply(body={"state": "FAILED", "code": "E117"}))
        assert_envelope(validate(wrapper), http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_breaker_does_not_block_replays(wrapper, wrapper_module, monkeypatch):
    validate(wrapper, PC, SUB)
    break_provider(wrapper, monkeypatch, wrapper_module)
    assert_envelope(validate(wrapper, PC, SUB), http_status=200, error_code=None, billed=False, replayed=True)


def test_a_submission_can_succeed_after_a_register_error_clears(wrapper, monkeypatch):
    """The provider replays by X-Call-Id, failures included, so a retry after a failure needs a new one."""
    broken, fixed = mock_provider.record_for("27BRKN2014PC777"), mock_provider.record_for(PC)
    monkeypatch.setattr(mock_provider, "record_for", lambda reg: broken)
    headers = {**ORG, "X-Submission-Id": "s-1"}
    assert_envelope(validate(wrapper, PC, headers), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    monkeypatch.setattr(mock_provider, "record_for", lambda reg: fixed)
    assert_envelope(validate(wrapper, PC, headers), http_status=200, error_code=None, billed=True)


# ---------------------------------------------------------------- security: limits, log injection, fairness
def test_security_oversized_body_is_refused(wrapper, provider):
    big = json.dumps({"registration_number": PC, "purpose": "x" * 20_000}).encode()
    headers = {**ORG, "Content-Type": "application/json"}
    for content in (big, iter([big])):  # with a Content-Length, and streamed without one
        assert_envelope(wrapper.post("/v1/validate", content=content, headers=headers), http_status=400,
                        error_code="MALFORMED_REQUEST", billed=False)
    assert usage(provider) == 0


@pytest.mark.parametrize("header", ["X-Org-Id", "X-Submission-Id"])
def test_security_overlong_ids_are_refused(wrapper, header):
    assert_envelope(validate(wrapper, PC, {**ORG, header: "a" * 201}), http_status=400,
                    error_code="MALFORMED_REQUEST", billed=False)


def test_security_endless_provider_reply_does_not_fill_memory(wrapper, wrapper_module, monkeypatch):
    sent = []

    def endless():
        while len(sent) < 1000:
            sent.append(1)
            yield b" " * 50_000
    fake_provider(monkeypatch, wrapper_module, lambda request: httpx.Response(200, content=endless()))
    assert_envelope(validate(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert len(sent) <= 6  # two pieces per attempt, then we hang up


@pytest.mark.parametrize("name_length, http_status, error_code",
                         [(60_000, 200, None), (70_000, 502, "REGISTRY_FAILURE")])
def test_security_reply_limit_also_applies_to_a_complete_reply(wrapper, wrapper_module, monkeypatch, name_length,
                                                               http_status, error_code):
    entity = {"EntityName": "A" * name_length, "IncorpDate": "17/03/2014", "EntityStatus": "LIVE"}
    fake_provider(monkeypatch, wrapper_module,
                  lambda request: httpx.Response(200, json={"state": "DONE", "entity": entity}))
    assert_envelope(validate(wrapper), http_status=http_status, error_code=error_code, billed=error_code is None)


def test_security_ids_cannot_forge_log_lines(wrapper, caplog):
    caplog.set_level(logging.INFO)
    fake = b"s1\x1b[2J\x85 org=org_victim outcome='FOUND"  # terminal codes, a line break, a quote, made-up fields
    validate(wrapper, PC, {**ORG, "X-Submission-Id": fake})
    assert "\x1b" not in caplog.text and "\x85" not in caplog.text
    assert "submission_id=\"s1\\x1b[2J" in caplog.text and "outcome='FOUND\"" in caplog.text  # all inside the quotes


def test_security_access_log_masks_a_number_put_in_the_url(wrapper, caplog):
    caplog.set_level(logging.INFO)
    # Exactly how uvicorn writes its access log.
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", f"/v1/x?n={PC}", "1.1", 404)
    assert "/v1/x?n=27**********481" in caplog.text and PC not in caplog.text


def test_security_time_in_the_queue_counts_against_the_budget(wrapper, wrapper_module, monkeypatch):
    def one_worker_thread():
        current_default_thread_limiter().total_tokens = 1
    gate, seen = gated_provider(monkeypatch, wrapper_module, [NO_MATCH, NO_MATCH])
    with TestClient(wrapper_module.app) as client:  # `with` keeps one event loop, so one set of worker threads
        client.portal.call(one_worker_thread)
        busy, first = run_in_parallel(client, 1, json={"registration_number": PC}, headers=ORG)
        monkeypatch.setattr(wrapper_module, "TOTAL_BUDGET", 1.2)  # for the queued request only
        queued, second = run_in_parallel(client, 1, json={"registration_number": LLP}, headers=ORG)
        assert charges(client)["charges"] == []  # billing still answers while every worker thread is busy
        time.sleep(0.3)
        gate.set()
        busy[0].join(5), queued[0].join(5)
    assert_envelope(first[0], http_status=200, error_code="NO_MATCH", billed=True)
    assert_envelope(second[0], http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert len(seen) == 1  # no provider call for an answer that would come too late
