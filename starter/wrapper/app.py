"""Registry validation API: POST /v1/validate in front of the registry provider.

Flow of one request: FastAPI checks headers and body -> normalise and format-check the number ->
one provider lookup -> map every shape of provider answer to one of our error codes -> charge only on success.
"""

import logging
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
FETCH_PATH = "/api/v3/entity/fetch"
ATTEMPT_TIMEOUT = 3.5  # seconds; the provider normally answers in under 1 s
PRICE = Decimal("6.00")  # INR per charged validation; Decimal because floats cannot hold money exactly
REG_PATTERN = re.compile(r"[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}")  # always used with fullmatch()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("wrapper")

app = FastAPI(title="Registry validation API")
http = httpx.Client(timeout=ATTEMPT_TIMEOUT)  # one pooled client for every provider call; tests patch it

MESSAGES = {
    None: "Company found.",
    "NO_MATCH": "No company matches this registration number.",
    "MALFORMED_REQUEST": "registration_number is not a valid registration number.",
    "REGISTRY_THROTTLED": "The registry is busy. Please retry in a few seconds.",
    "REGISTRY_FAILURE": "The registry lookup could not be completed. Please retry.",
    "REGISTRY_TIMEOUT": "The registry did not answer in time. Please retry.",
}
# Provider FAILED codes we know. E214 ("could not serve this entity") gives the same answer on retry.
FAILED_CODES = {"E117": "MALFORMED_REQUEST", "E214": "REGISTRY_FAILURE", "E388": "REGISTRY_THROTTLED"}

OrgId = Annotated[str, Header(min_length=1)]  # X-Org-Id, required and non-empty
SubmissionId = Annotated[str | None, Header(min_length=1)]  # X-Submission-Id, optional; if sent, non-empty


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # keep unknown fields: replays compare every field exactly
    registration_number: str
    purpose: str | None = None  # free text: never sent to the provider, never returned, never logged


def money(amount: Decimal) -> str:
    return f"{amount:.2f}"  # the API shows money as strings with two decimals


class Ledger:
    """Charges per org. The lock matters: sync endpoints run in a thread pool, so requests run in parallel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._charges: dict[str, list[dict]] = defaultdict(list)  # org_id -> charges, in order

    def charge(self, org_id: str, submission_id: str | None, error_code: str | None) -> None:
        with self._lock:
            self._charges[org_id].append({"submission_id": submission_id, "error_code": error_code, "amount": PRICE})
        log.info("charge_booked org=%s submission_id=%s amount=%s", org_id, submission_id, money(PRICE))

    def statement(self, org_id: str) -> dict:
        with self._lock:
            charges = list(self._charges.get(org_id, ()))  # copy under the lock; .get() adds no empty orgs
        return {"org_id": org_id, "currency": "INR", "total": money(sum((c["amount"] for c in charges), Decimal(0))),
                "charges": [{**c, "amount": money(c["amount"])} for c in charges]}


LEDGER = Ledger()


@app.exception_handler(RequestValidationError)
def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    # exc.errors() echoes the input (maybe a registration number), so report only *where* it failed.
    where = {str(error["loc"][0]) for error in exc.errors() if error.get("loc")}
    log.info("rejected reason=invalid_request where=%s", ",".join(sorted(where)))
    problems = []
    if "header" in where:
        problems.append("the X-Org-Id header is required and headers must not be empty")
    if where - {"header"}:
        problems.append("the body must be a JSON object with registration_number as a string")
    return envelope("MALFORMED_REQUEST", "Invalid request: " + "; ".join(problems or ["unknown problem"]) + ".")


@app.exception_handler(Exception)
def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    # Safety net so a bug never reaches a customer as a bare 500 page. Nothing is charged: charging is the
    # last step of a successful lookup. Log the type only; the message could contain request data.
    log.error("unexpected_error path=%s type=%s", request.url.path, type(exc).__name__)
    return envelope("REGISTRY_FAILURE", MESSAGES["REGISTRY_FAILURE"])


def mask(reg: str) -> str:
    """27BRKN2014PC481 -> 27**********481: first 2 and last 3 characters stay."""
    return reg[:2] + "*" * (len(reg) - 5) + reg[-3:]


def parse_date(value: str) -> str:
    """Provider dates come as DD/MM/YYYY (companies) or YYYY-MM-DD (LLPs); we always return YYYY-MM-DD."""
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError("unrecognised date format")


def read_entity(entity: dict) -> dict:
    """The provider sends CamelCase fields for companies and snake_case fields for LLPs.
    Raises KeyError/TypeError/ValueError when the entity is in neither shape."""
    if "EntityName" in entity:
        name, incorporated, status = entity["EntityName"], entity["IncorpDate"], entity["EntityStatus"]
    else:
        name, incorporated, status = entity["entity_name"], entity["incorp_date"], entity["entity_status"]
    if not all(isinstance(value, str) and value for value in (name, status)):
        raise ValueError("empty or non-text field")
    return {"entity_name": name, "incorporated_on": parse_date(incorporated), "entity_status": status}


@dataclass(frozen=True)
class Outcome:
    error_code: str | None    # None means the company was found
    entity: dict | None = None


def map_reply(resp: httpx.Response) -> Outcome:
    """Every shape the provider can send ends in a defined error code; nothing here raises."""
    if resp.status_code == 429:
        return Outcome("REGISTRY_THROTTLED")       # what the provider really sends when it throttles
    if resp.status_code != 200:
        return Outcome("REGISTRY_FAILURE")         # 5xx, HTML maintenance pages, other 4xx
    try:
        body = resp.json()
    except ValueError:                             # truncated or non-JSON body
        return Outcome("REGISTRY_FAILURE")
    if not isinstance(body, dict):
        return Outcome("REGISTRY_FAILURE")
    if body.get("state") == "FAILED":              # the documented error form: HTTP 200 with a code
        return Outcome(FAILED_CODES.get(body.get("code"), "REGISTRY_FAILURE"))
    if body.get("state") != "DONE" or "entity" not in body:
        return Outcome("REGISTRY_FAILURE")         # we only charge for an answer we fully understood
    if body["entity"] is None:
        return Outcome("NO_MATCH")
    try:
        return Outcome(None, read_entity(body["entity"]))
    except (KeyError, TypeError, ValueError):      # a new or broken entity schema
        return Outcome("REGISTRY_FAILURE")


def lookup(reg: str) -> Outcome:
    """One provider call. The provider's body is never logged: it can hold names and personal data."""
    started = time.monotonic()
    try:
        resp = http.post(f"{PROVIDER_URL}{FETCH_PATH}", json={"brn": reg}, timeout=ATTEMPT_TIMEOUT)
    except httpx.TimeoutException:                 # before TransportError: ReadTimeout is both
        outcome, status = Outcome("REGISTRY_TIMEOUT"), "timeout"
    except httpx.TransportError:                   # connection refused or reset
        outcome, status = Outcome("REGISTRY_FAILURE"), "unreachable"
    else:
        outcome, status = map_reply(resp), resp.status_code
    log.info("provider_reply http=%s elapsed_ms=%d outcome=%s",
             status, (time.monotonic() - started) * 1000, outcome.error_code or "FOUND")
    return outcome


def run_lookup(org_id: str, submission_id: str | None, reg: str) -> JSONResponse:
    """Look the number up and charge exactly when the answer is a success (found or NO_MATCH)."""
    outcome = lookup(reg)
    code = outcome.error_code
    if code not in SUCCESS_CODES:
        return envelope(code, MESSAGES[code])
    data = None if outcome.entity is None else {"registration_number_masked": mask(reg), **outcome.entity}
    response = envelope(code, MESSAGES[code], data)  # built first, so nothing can fail after the charge
    LEDGER.charge(org_id, submission_id, code)
    return response


@app.post("/v1/validate")
def validate(body: ValidateRequest, x_org_id: OrgId, x_submission_id: SubmissionId = None) -> JSONResponse:
    reg = body.registration_number.strip().upper()  # normalise once; everything below uses reg
    if not REG_PATTERN.fullmatch(reg):
        log.info("rejected org=%s submission_id=%s reason=bad_format length=%d", x_org_id, x_submission_id, len(reg))
        return envelope("MALFORMED_REQUEST", MESSAGES["MALFORMED_REQUEST"])
    log.info("validate org=%s submission_id=%s reg=%s", x_org_id, x_submission_id, mask(reg))
    return run_lookup(x_org_id, x_submission_id, reg)


@app.get("/v1/billing")
def billing(x_org_id: OrgId) -> dict:
    return LEDGER.statement(x_org_id)  # internal read: plain JSON, not the envelope
