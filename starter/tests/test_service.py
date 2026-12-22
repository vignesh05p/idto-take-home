"""Regression tests for ticket #5823 against the current service (POST /screen), through the API.

RC1 to RC4 are the root causes in docs/RCA.md. Every test marked with one fails on the original service/app.py
(README, "Before and after").
"""

import json
import logging
import re
import threading
import time
from collections import Counter
from pathlib import Path

import httpx
import pytest

from provider import mock_provider
from service import app as service_app
from tests.helpers import assert_envelope

PC, LLP = "27BRKN2014PC481", "33DNBR2017LL219"
NO_ENTITY, REGISTER_ERROR = "27BRKN2014PC310", "24VRDL2019PC777"
ORG = {"X-Org-Id": "org_demo"}
SUB = {**ORG, "X-Submission-Id": "S-1"}


def screen(client, reg=PC, headers=SUB, **extra):
    return client.post("/screen", json={"registration_number": reg, **extra}, headers=headers)


def charges(client, org="org_demo"):
    return client.get("/charge-log", headers={"X-Org-Id": org}).json()


def fake_provider(monkeypatch, handler):
    """Replace the provider with `handler`, for replies the mock can't produce."""
    monkeypatch.setattr("service.app.http", httpx.Client(transport=httpx.MockTransport(handler)))


# ---------------------------------------------------------------- RC1: LLP replies have another shape
def test_rc1_llp_is_found_and_keeps_the_screen_date_format(service):
    body = assert_envelope(screen(service, LLP), http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number": LLP, "entity_name": "QUORVIN TEXTILES LLP",
                            "incorporated_on": "17/03/2017", "entity_status": "LIVE"}
    assert len(charges(service)) == 1


# ---------------------------------------------------------------- RC2: charged even when the check crashed
@pytest.mark.parametrize("entity", [
    {"NewName": "X"}, {"EntityName": "X"}, ["X"], "X",
    {"EntityName": "  ", "IncorpDate": "17/03/2014", "EntityStatus": "LIVE"}])  # a blank name is no answer
def test_rc2_a_reply_we_cannot_read_is_an_error_and_free(service, monkeypatch, entity):
    fake_provider(monkeypatch, lambda request: httpx.Response(200, json={"state": "DONE", "entity": entity}))
    response = screen(service)
    assert charges(service) == []
    assert_envelope(response, http_status=502, error_code="REGISTRY_FAILURE", billed=False)


@pytest.mark.parametrize("http_status, body, level, reason", [
    (200, {"state": "DONE", "entity": {"legalName": "SECRET LLP"}}, "ERROR", "unknown_format"),
    (200, {"state": "DONE"}, "ERROR", "unknown_format"),
    (200, {"state": "FAILED", "code": "E214", "note": "SECRET"}, "INFO", "failed_E214"),
    (200, {"state": "FAILED", "code": "SECRET"}, "INFO", "failed_other"),
    (503, {}, "INFO", "http_error"),
])
def test_the_log_tells_a_new_format_from_other_failures(service, monkeypatch, caplog, http_status, body, level, reason):
    """The next format change must set off an alert on day one, not a customer's ticket."""
    caplog.set_level(logging.INFO)
    fake_provider(monkeypatch, lambda request: httpx.Response(http_status, json=body))
    screen(service)
    lines = [(r.levelname, r.getMessage().rpartition("reason=")[2])
             for r in caplog.records if "_reply" in r.getMessage()]
    assert lines == [(level, reason)]
    assert "SECRET" not in caplog.text


# ---------------------------------------------------------------- RC3: provider errors were billed
def test_rc3_register_error_is_free(service):
    for _ in range(5):  # what the customer's client did
        assert_envelope(screen(service, REGISTER_ERROR), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert charges(service) == []


# ---------------------------------------------------------------- RC1 + RC2 + RC3: the real Friday night
def test_friday_night_replayed_from_the_log(service, monkeypatch):
    """Sorrel's batch of 27 Nov with the provider replies we logged, and their client: up to 4 retries.
    The original books 44 charges, as in the ticket. Now 15: the 9 that worked then, plus the 6 LLPs that crashed."""
    replies, numbers = {}, {}
    for line in (Path(__file__).parents[1] / "support/service.log").read_text().splitlines():
        if found := re.match(r"2026-11-27 .* org=org_sorrel submission_id=(\S+) registration_number=(\S+)", line):
            numbers[found[1]] = found[2]
            current = found[2]
        elif reply := re.match(r"2026-11-27 0.* source_reply http=(\d+) .*? body=(.*)", line):
            replies[current] = httpx.Response(int(reply[1]), text=reply[2])  # retries got the same reply each time
    fake_provider(monkeypatch, lambda request: replies[json.loads(request.content)["brn"]])
    final = Counter()
    for submission_id, number in numbers.items():
        for _ in range(5):
            response = screen(service, number, {"X-Org-Id": "org_sorrel", "X-Submission-Id": submission_id})
            if response.status_code == 200:
                break
        final[response.status_code] += 1
    assert len(charges(service, "org_sorrel")) == 15
    assert final == {200: 15, 502: 3}  # the 3: two sent during the outage, one number the register can't serve


# ---------------------------------------------------------------- RC4: a repeat was a new lookup and a new charge
@pytest.mark.parametrize("number, error_code", [(PC, None), (NO_ENTITY, "NO_MATCH")])
def test_rc4_repeats_are_replayed_and_charged_once(service, provider, number, error_code):
    first = assert_envelope(screen(service, number), http_status=200, error_code=error_code, billed=True)
    for same_number in (number, f" {number.lower()} "):
        again = assert_envelope(screen(service, same_number), http_status=200, error_code=error_code, billed=False,
                                replayed=True)
        assert {**again, "billed": True} == {**first, "replayed": True}
    assert len(charges(service)) == 1
    assert provider.get("/_usage").json()["billable_calls"] == 1


def test_rc4_same_id_with_another_body_is_a_conflict(service):
    screen(service, director_name="A")
    for reg, extra in ((LLP, {"director_name": "A"}), (PC, {"director_name": "B"}), (PC, {})):
        assert_envelope(screen(service, reg, **extra), http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)
    assert len(charges(service)) == 1


def test_rc4_duplicate_in_flight_waits_and_is_charged_once(service, monkeypatch):
    gate, calls = threading.Event(), []

    def slow(request):
        calls.append(1)
        gate.wait(5)
        return httpx.Response(200, json={"state": "DONE", "entity": None})
    fake_provider(monkeypatch, slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(screen(service).json())) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.3)  # long enough for all three to be inside /screen
    gate.set()
    for thread in threads:
        thread.join(5)
    assert sorted(result["billed"] for result in results) == [False, False, True]
    assert len(charges(service)) == len(calls) == 1


def test_an_error_is_not_remembered(service, provider):
    provider.post("/_mode/outage")
    assert_envelope(screen(service), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    provider.post("/_mode/normal")
    assert_envelope(screen(service), http_status=200, error_code=None, billed=True)
    assert len(charges(service)) == 1


def test_a_submission_can_succeed_after_a_register_error_clears(service, monkeypatch):
    """The provider replays by X-Call-Id, failures included, so a retry after a failure needs a new one."""
    broken, fixed = mock_provider.record_for(REGISTER_ERROR), mock_provider.record_for(PC)
    monkeypatch.setattr(mock_provider, "record_for", lambda reg: broken)
    assert_envelope(screen(service), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    monkeypatch.setattr(mock_provider, "record_for", lambda reg: fixed)
    assert_envelope(screen(service), http_status=200, error_code=None, billed=True)


def test_retrying_a_broken_reply_is_not_billed_to_us_twice(service, provider):
    provider.post("/_mode/malformed")  # the provider bills this lookup, but we can't read its answer
    assert_envelope(screen(service), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    provider.post("/_mode/normal")
    assert_envelope(screen(service), http_status=200, error_code=None, billed=True)
    assert provider.get("/_usage").json()["billable_calls"] == 1


def test_customers_do_not_share_submission_ids_and_no_id_means_a_new_check(service):
    for headers in (SUB, {**SUB, "X-Org-Id": "org_other"}, ORG, ORG):
        assert_envelope(screen(service, headers=headers), http_status=200, error_code=None, billed=True)
    assert len(charges(service)) == 3 and len(charges(service, "org_other")) == 1


# ---------------------------------------------------------------- personal data in our logs
@pytest.mark.parametrize("number", [PC, LLP, NO_ENTITY, REGISTER_ERROR, "27brkn2014pc48"])
def test_logs_hold_no_number_name_or_provider_body(service, caplog, number):
    caplog.set_level(logging.INFO)
    screen(service, number, {**ORG, "X-Submission-Id": f"S-{number}"}, director_name="TEST DIRECTOR")
    ours = "\n".join(record.getMessage() for record in caplog.records if record.name != "httpx")
    assert "S-" in ours  # we did log the request
    for secret in ("TEST DIRECTOR", "QUORVIN", '"state"', "HaldenCorporateData"):
        assert secret not in ours
    assert not re.search(r"\d{2}[A-Z]{4}\d{4}[A-Z]{2}\d{3}", ours, re.IGNORECASE)


def test_access_log_masks_a_number_put_in_the_url(service, caplog):
    caplog.set_level(logging.INFO)
    # Exactly how uvicorn writes its access log.
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", f"/x?n={PC}", "1.1", 404)
    assert "/x?n=27**********481" in caplog.text and PC not in caplog.text


# ---------------------------------------------------------------- the rest of the error table
@pytest.mark.parametrize("headers, content", [
    ({}, json.dumps({"registration_number": PC})),
    ({"X-Org-Id": ""}, json.dumps({"registration_number": PC})),
    (ORG, ""), (ORG, "{"), (ORG, "[]"), (ORG, "{}"), (ORG, b"\xff"),
    (ORG, '{"registration_number": 5}'), (ORG, '{"registration_number": "27BRKN2014PC48"}'),
    (ORG, '{"registration_number": "00BRKN2014PC481"}'),  # well formed, but the provider rejects it
])
def test_bad_requests_get_the_400_envelope_and_are_free(service, headers, content):
    response = service.post("/screen", content=content, headers={"Content-Type": "application/json", **headers})
    assert_envelope(response, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert charges(service) == []


@pytest.mark.parametrize("mode, http_status, error_code", [
    ("outage", 502, "REGISTRY_FAILURE"), ("malformed", 502, "REGISTRY_FAILURE"),
    ("ratelimit", 429, "REGISTRY_THROTTLED"),
])
def test_provider_trouble_is_a_defined_error_and_free(service, provider, mode, http_status, error_code):
    provider.post(f"/_mode/{mode}")
    assert_envelope(screen(service), http_status=http_status, error_code=error_code, billed=False)
    assert charges(service) == []


@pytest.mark.parametrize("failure, http_status, error_code", [
    (httpx.ReadTimeout("slow"), 504, "REGISTRY_TIMEOUT"), (httpx.ConnectError("refused"), 502, "REGISTRY_FAILURE"),
])
def test_no_answer_from_the_provider_is_a_defined_error_and_free(service, monkeypatch, failure, http_status,
                                                                 error_code):
    def fail(request):
        raise failure
    fake_provider(monkeypatch, fail)
    assert_envelope(screen(service), http_status=http_status, error_code=error_code, billed=False)
    assert charges(service) == []


def test_we_give_up_on_a_silent_provider_after_seconds_not_minutes(service, monkeypatch):
    seen = []

    def silent(request):
        seen.append(request.extensions["timeout"])
        raise httpx.ReadTimeout("no answer", request=request)
    monkeypatch.setattr(service_app, "http",
                        httpx.Client(transport=httpx.MockTransport(silent), timeout=service_app.http.timeout))
    screen(service)
    assert [(t["read"], t["connect"]) for t in seen] == [(3.5, 3.5)]  # one try; it was 45 seconds


def test_a_reply_that_drips_in_slowly_is_cut_off(service, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def drip():
        for _ in range(60):  # one byte a second: no single read is ever slow
            now[0] += 1
            yield b" "
    fake_provider(monkeypatch, lambda request: httpx.Response(200, content=drip()))
    assert_envelope(screen(service, headers=ORG), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert now[0] - 1000 <= service_app.PROVIDER_TIMEOUT + 1  # at most the one read in progress


def test_an_endless_reply_does_not_fill_memory(service, monkeypatch):
    sent = []

    def endless():
        while len(sent) < 1000:
            sent.append(1)
            yield b" " * 50_000
    fake_provider(monkeypatch, lambda request: httpx.Response(200, content=endless()))
    assert_envelope(screen(service), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert len(sent) <= 2


def test_a_bug_in_our_code_is_an_envelope_free_and_leaks_nothing(service, monkeypatch, caplog):
    def bug(request):
        raise RuntimeError(f"crash about {PC}")
    fake_provider(monkeypatch, bug)
    assert_envelope(screen(service), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert charges(service) == [] and PC not in caplog.text


def test_charge_log_shape_is_unchanged(service):
    screen(service)
    assert charges(service) == [{"org_id": "org_demo", "submission_id": "S-1", "amount": 6.0}]
