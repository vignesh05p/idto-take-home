"""Current production integration (v2): POST /screen, one charge per successful registry check.

Fixed after ticket #5823 (docs/RCA.md). The rules that protect money and personal data come from wrapper/, so the old
and the new API share one tested copy: registry.py reads provider replies, state.py remembers submission ids, privacy.py
masks. Unlike the wrapper, /screen asks the provider once and never retries: its customers' clients already do.
"""

import json
import logging
import os
import time
import traceback
import uuid
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException

from common.envelope import SUCCESS_CODES, envelope
from wrapper.privacy import REG_NUMBER, mask, mask_log_values, private_hash
from wrapper.registry import TIMED_OUT, UNAVAILABLE, Outcome, map_reply
from wrapper.state import SubmissionStore

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE_PER_CHECK = 6.00
PROVIDER_TIMEOUT = 3.5  # seconds; was 45. The slowest reply in the ticket's log took 0.75 s
DUPLICATE_WAIT = 11.0  # seconds a repeat waits for the first request with its submission id

MESSAGES = {
    None: "Company found.",
    "NO_MATCH": "No company matches this registration number.",
    "MALFORMED_REQUEST": "Send X-Org-Id and a JSON body with a valid registration_number.",
    "SUBMISSION_CONFLICT": "This X-Submission-Id was already used with a different request body.",
    "REGISTRY_THROTTLED": "The registry is busy. Please retry in a few seconds.",
    "REGISTRY_FAILURE": "The registry lookup could not be completed.",
    "REGISTRY_TIMEOUT": "The registry did not answer in time. Please retry.",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("regcheck")
for logger in (log, logging.getLogger("uvicorn.access")):
    logger.addFilter(mask_log_values)

app = FastAPI(title="Registry check service v2")
http = httpx.Client(timeout=PROVIDER_TIMEOUT)
LEDGER: list[dict] = []
SUBMISSIONS = SubmissionStore()

OrgId = Annotated[str, Header(min_length=1)]
SubmissionId = Annotated[str | None, Header(min_length=1)]


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # keep unknown fields: a repeat must match every field
    registration_number: str
    director_name: str | None = None  # personal data: never logged or sent to the provider


def book_charge(org_id: str, submission_id: str | None) -> None:
    LEDGER.append({"org_id": org_id, "submission_id": submission_id, "amount": PRICE_PER_CHECK})
    log.info("charge_booked org=%r submission_id=%r amount=%.2f", org_id, submission_id, PRICE_PER_CHECK)


def error(code: str) -> JSONResponse:
    return envelope(code, MESSAGES[code])


@app.middleware("http")
async def guard(request: Request, call_next) -> Response:
    """A bug becomes our envelope, free of charge. We log only where it happened: its text can hold request data."""
    try:
        return await call_next(request)
    except Exception as exc:
        where = traceback.extract_tb(exc.__traceback__)[-1]  # the line that raised
        log.error("unexpected_error type=%s at=%s:%d",
                  type(exc).__name__, os.path.basename(where.filename), where.lineno)
        return error("REGISTRY_FAILURE")


@app.exception_handler(RequestValidationError)
@app.exception_handler(HTTPException)
async def bad_request(request: Request, exc: Exception) -> Response:
    if isinstance(exc, HTTPException) and exc.status_code != 400:  # 404 and 405 keep the framework's answer
        return await http_exception_handler(request, exc)
    log.info("rejected reason=invalid_request")
    return error("MALFORMED_REQUEST")


def provider_call_id(org_id: str, submission_id: str | None, reg: str) -> str:
    """The provider bills once per X-Call-Id, so a customer's retries of one submission share one. It replays FAILED
    answers too, so each of those moves us on to a new one; it doesn't bill them."""
    if submission_id is None:
        return uuid.uuid4().hex
    return private_hash(org_id, submission_id, reg, str(SUBMISSIONS.refusals[org_id, submission_id]))


def ask_provider(reg: str, call_id: str) -> Outcome:
    started, status = time.monotonic(), "none"
    try:
        resp = http.post(f"{PROVIDER_URL}/api/v3/entity/fetch", json={"brn": reg}, headers={"X-Call-Id": call_id})
        status, outcome = resp.status_code, map_reply(resp.status_code, resp.content)
    except httpx.TimeoutException:
        outcome = TIMED_OUT
    except httpx.RequestError:
        outcome = UNAVAILABLE
    log.info("source_reply http=%s elapsed_ms=%d outcome=%s",
             status, (time.monotonic() - started) * 1000, outcome.error_code or "FOUND")
    return outcome


def look_up_and_charge(org_id: str, submission_id: str | None, reg: str) -> tuple[JSONResponse, dict | None]:
    """Charge only for a success, as the last step. Returns the response and, for a success, what to replay."""
    outcome = ask_provider(reg, provider_call_id(org_id, submission_id, reg))
    code, data = outcome.error_code, None
    if outcome.refused and submission_id is not None:
        SUBMISSIONS.refusals[org_id, submission_id] += 1  # the next try gets a new X-Call-Id
    if code not in SUCCESS_CODES:
        return error(code), None
    if outcome.entity:
        year, month, day = outcome.entity["incorporated_on"].split("-")
        data = {"registration_number": reg, **outcome.entity, "incorporated_on": f"{day}/{month}/{year}"}
    result = {"error_code": code, "message": MESSAGES[code], "data": data}
    response = envelope(**result)
    book_charge(org_id, submission_id)
    return response, result


@app.post("/screen")
def check(req: CheckRequest, x_org_id: OrgId, x_submission_id: SubmissionId = None) -> JSONResponse:
    reg = req.registration_number.strip().upper()  # normalise once; everything below uses reg
    if not REG_NUMBER.fullmatch(reg):
        log.info("rejected org=%r submission_id=%r reason=bad_format", x_org_id, x_submission_id)
        return error("MALFORMED_REQUEST")
    log.info("request received org=%r submission_id=%r reg=%s", x_org_id, x_submission_id, mask(reg))
    if x_submission_id is None:
        return look_up_and_charge(x_org_id, None, reg)[0]

    key = (x_org_id, x_submission_id)
    fields = {**req.model_dump(exclude_unset=True), "registration_number": reg}
    fingerprint = private_hash(json.dumps(fields, sort_keys=True))
    decision, previous = SUBMISSIONS.claim(key, fingerprint, time.monotonic() + DUPLICATE_WAIT)
    if decision != "proceed":
        log.info("not_looked_up org=%r submission_id=%r reason=%s", x_org_id, x_submission_id, decision)
        return envelope(**previous, billed=False, replayed=True) if decision == "replay" else error(decision)
    result = None
    try:
        response, result = look_up_and_charge(x_org_id, x_submission_id, reg)
    finally:
        SUBMISSIONS.release(key, fingerprint, result)  # only this: the old finally also booked the charge
    return response


@app.get("/charge-log")
def charges(x_org_id: OrgId) -> list[dict]:
    return [row for row in LEDGER if row["org_id"] == x_org_id]
