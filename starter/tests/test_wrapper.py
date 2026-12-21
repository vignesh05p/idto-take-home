"""Part 1: POST /v1/validate and GET /v1/billing, through the API, against the in-process mock provider."""

import pytest

from tests.helpers import assert_envelope

ORG = {"X-Org-Id": "org_demo"}
PC = "27BRKN2014PC481"   # private company, CamelCase reply with DD/MM/YYYY
LLP = "33DNBR2017LL219"  # LLP, snake_case reply with YYYY-MM-DD


def validate(client, reg=PC, headers=ORG, **body):
    return client.post("/v1/validate", json={"registration_number": reg, **body}, headers=headers)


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
