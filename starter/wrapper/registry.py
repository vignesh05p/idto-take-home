"""Reads the provider's replies. Pure functions: no network, no state, no logging."""

import json
from dataclasses import dataclass
from datetime import datetime

# FAILED codes we know. E214 ("could not serve this entity") gives the same answer on every retry.
FAILED_CODES = {"E117": "MALFORMED_REQUEST", "E214": "REGISTRY_FAILURE", "E388": "REGISTRY_THROTTLED"}


@dataclass(frozen=True)
class Outcome:
    error_code: str | None  # None means the company was found
    entity: dict | None = None
    retryable: bool = False  # the provider is in trouble: another try may work, and is free with the same X-Call-Id
    refused: bool = False  # the provider answered FAILED, and will replay that for this X-Call-Id: next time, a new one


UNUSABLE = Outcome("REGISTRY_FAILURE")  # a reply we can't use; asking again would get the same one
UNAVAILABLE = Outcome("REGISTRY_FAILURE", retryable=True)
TIMED_OUT = Outcome("REGISTRY_TIMEOUT", retryable=True)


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
    if not all(isinstance(value, str) and value for value in (name, status)):
        raise ValueError("empty or non-text field")
    return {"entity_name": name, "incorporated_on": parse_date(incorporated), "entity_status": status}


def map_reply(status: int, content: bytes) -> Outcome:
    """Every reply ends in a defined outcome; nothing here raises. Success only for a reply we fully understood."""
    if status == 429:  # how throttling really arrives; the docs say 200 with E388, handled below
        return Outcome("REGISTRY_THROTTLED")  # not retryable: the provider bills us for every request it throttles
    if status >= 500:  # including HTML maintenance pages
        return UNAVAILABLE
    if status != 200:  # other 4xx, redirects
        return UNUSABLE
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):  # truncated, not JSON, or nested absurdly deep
        return UNAVAILABLE
    if not isinstance(body, dict):
        return UNUSABLE
    if body.get("state") == "FAILED":
        code = FAILED_CODES.get(str(body.get("code")), "REGISTRY_FAILURE")  # str(): a list can't be a key
        return Outcome(code, refused=True)
    if body.get("state") != "DONE" or "entity" not in body:
        return UNUSABLE
    if body["entity"] is None:
        return Outcome("NO_MATCH")
    try:
        return Outcome(None, read_entity(body["entity"]))
    except (KeyError, TypeError, ValueError):  # an entity shape we have never seen
        return UNUSABLE
