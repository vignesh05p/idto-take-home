"""Part 1: POST /v1/validate and GET /v1/billing, through the API, against the in-process mock provider."""

import json
import sys

import httpx
import pytest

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
    pytest.param({"json": [PC], "headers": ORG}, id="JSON array"),
    pytest.param({"json": {}, "headers": ORG}, id="no registration_number"),
    pytest.param({"json": {"registration_number": 27}, "headers": ORG}, id="number not a string"),
    pytest.param({"json": {"registration_number": None}, "headers": ORG}, id="null registration_number"),
    pytest.param({"json": {"registration_number": PC, "purpose": 5}, "headers": ORG}, id="purpose not a string"),
])
def test_bad_request_is_400_envelope(wrapper, kwargs):
    assert_envelope(wrapper.post("/v1/validate", **kwargs), http_status=400, error_code="MALFORMED_REQUEST",
                    billed=False)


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


def test_unexpected_bug_still_returns_the_envelope(wrapper, wrapper_module, monkeypatch):
    def boom(reg):
        raise RuntimeError("bug")
    monkeypatch.setattr(wrapper_module, "lookup", boom)
    assert_envelope(validate(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)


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


def test_money_adds_up_exactly(wrapper):
    for _ in range(10):  # 10 x 6.00 = 60.00; summing floats like 0.1 would drift, Decimal does not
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
