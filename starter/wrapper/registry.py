"""Asks the provider and reads its replies: one tested copy for the wrapper and for service/app.py. Keeps no state."""

import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime

import httpx

FETCH_PATH = "/api/v3/entity/fetch"
MAX_REPLY = 64 * 1024  # bytes; a real reply is under 1 KB
UNKNOWN_FORMAT = "unknown_format"  # set an alert on this word: the provider changed its format (ticket #5823)

# FAILED codes we know. E214 ("could not serve this entity") gives the same answer on every retry.
FAILED_CODES = {"E117": "MALFORMED_REQUEST", "E214": "REGISTRY_FAILURE", "E388": "REGISTRY_THROTTLED"}


@dataclass(frozen=True)
class Outcome:
    error_code: str | None  # None means the company was found
    entity: dict | None = None
    retryable: bool = False  # the provider is in trouble: another try may work, and is free with the same X-Call-Id
    reason: str = ""  # for our log only: which kind of failure this was
    refused: bool = False  # the provider answered FAILED, and will replay that for this X-Call-Id: next time, a new one


UNREADABLE = Outcome("REGISTRY_FAILURE", reason=UNKNOWN_FORMAT)  # asking again would get the same reply
UNAVAILABLE = Outcome("REGISTRY_FAILURE", retryable=True, reason="broken_reply")
TIMED_OUT = Outcome("REGISTRY_TIMEOUT", retryable=True, reason="timeout")


def parse_date(value: str) -> str:
    """Dates come as DD/MM/YYYY (companies) or YYYY-MM-DD (LLPs); we always return YYYY-MM-DD."""
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError("unrecognised date format")


def read_entity(entity: dict) -> dict:
    """Companies come in CamelCase, LLPs in snake_case. Any other shape raises KeyError, TypeError or ValueError."""
    if "EntityName" in entity:
        name, incorporated, status = entity["EntityName"], entity["IncorpDate"], entity["EntityStatus"]
    else:
        name, incorporated, status = entity["entity_name"], entity["incorp_date"], entity["entity_status"]
    if not all(isinstance(value, str) and value.strip() for value in (name, status)):
        raise ValueError("empty or non-text field")
    return {"entity_name": name, "incorporated_on": parse_date(incorporated), "entity_status": status}


def map_reply(status: int, content: bytes) -> Outcome:
    """Every reply ends in a defined outcome; nothing here raises. Success only for a reply we fully understood."""
    if status == 429:  # how throttling really arrives; the docs say 200 with E388, handled below
        # not retryable: the provider bills us for every request it throttles
        return Outcome("REGISTRY_THROTTLED", reason="throttled")
    if status >= 500:  # including HTML maintenance pages
        return replace(UNAVAILABLE, reason="http_error")
    if status != 200:  # other 4xx, redirects
        return Outcome("REGISTRY_FAILURE", reason="http_error")
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):  # truncated, not JSON, or nested absurdly deep
        return UNAVAILABLE
    if not isinstance(body, dict):
        return UNREADABLE
    if body.get("state") == "FAILED":
        code = str(body.get("code"))  # str(): a list can't be a key
        known = code in FAILED_CODES  # we log only codes we know: anything else is the provider's free text
        return Outcome(FAILED_CODES.get(code, "REGISTRY_FAILURE"), refused=True,
                       reason=f"failed_{code if known else 'other'}")
    if body.get("state") != "DONE" or "entity" not in body:
        return UNREADABLE
    if body["entity"] is None:
        return Outcome("NO_MATCH")
    try:
        return Outcome(None, read_entity(body["entity"]))
    except (KeyError, TypeError, ValueError):  # an entity shape we have never seen
        return UNREADABLE


def ask_provider(http: httpx.Client, url: str, reg: str, call_id: str, timeout: float, log: logging.Logger) -> Outcome:
    """One attempt. We log its status, timing and outcome, never its body: that can hold names and personal data."""
    started, status, content = time.monotonic(), "none", bytearray()
    try:
        with http.stream("POST", f"{url}{FETCH_PATH}", json={"brn": reg}, headers={"X-Call-Id": call_id},
                         timeout=timeout) as resp:
            status = resp.status_code
            for chunk in resp.iter_bytes():
                content += chunk
                if len(content) > MAX_REPLY:
                    raise httpx.RequestError("reply too big")  # hang up; handled below as a broken reply
                # httpx times each read, not the whole reply: a provider sending one byte a second never trips it.
                if time.monotonic() - started > timeout:
                    raise httpx.ReadTimeout("reply too slow")
        outcome = map_reply(status, content)
    except httpx.TimeoutException:  # before RequestError, its parent class
        outcome = TIMED_OUT
    except httpx.RequestError:  # refused, reset, or a reply that cannot be decoded
        outcome = UNAVAILABLE
    log.log(logging.ERROR if outcome.reason == UNKNOWN_FORMAT else logging.INFO,
            "provider_reply http=%s elapsed_ms=%d outcome=%s reason=%s",
            status, (time.monotonic() - started) * 1000, outcome.error_code or "FOUND", outcome.reason or "-")
    return outcome
