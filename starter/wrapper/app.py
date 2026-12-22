"""Registry validation API: POST /v1/validate and GET /v1/billing.

One request: check headers and body -> normalise and check the number -> submission id (replay, conflict, wait or
proceed) -> ask the provider -> charge only on success -> remember the success for replays.

registry.py reads provider replies, state.py holds what we remember, privacy.py keeps personal data in.
"""

import json
import logging
import os
import time
import uuid
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException
from starlette.middleware.body_limit import RequestBodyLimitMiddleware

from common.envelope import SUCCESS_CODES, envelope
from wrapper.privacy import REG_NUMBER, mask, mask_log_values, private_hash
from wrapper.registry import TIMED_OUT, UNAVAILABLE, Outcome, map_reply
from wrapper.state import CircuitBreaker, Ledger, SubmissionStore

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
FETCH_PATH = "/api/v3/entity/fetch"

# Seconds. Three attempts and their pauses just fit the budget: 3.5 + 0.2 + 3.5 + 0.4 + 3.4 = 11.
ATTEMPT_TIMEOUT = 3.5
TOTAL_BUDGET = 11.0  # the whole request, including any wait for a duplicate in flight
MAX_ATTEMPTS = 3
RETRY_PAUSE = 0.2  # times the attempt number
MIN_ATTEMPT = 1.0  # the provider answers in under 1 s; a shorter attempt could fail even when it is healthy

MAX_BODY = 16 * 1024  # bytes; a real request is under 1 KB
MAX_REPLY = 64 * 1024  # bytes; a real reply is under 1 KB
MAX_ID = 200  # characters

MESSAGES = {
    None: "Company found.",
    "NO_MATCH": "No company matches this registration number.",
    "MALFORMED_REQUEST": "registration_number is not a valid registration number.",
    "SUBMISSION_CONFLICT": "This X-Submission-Id was already used with a different request body.",
    "REGISTRY_THROTTLED": "The registry is busy. Please retry in a few seconds.",
    "REGISTRY_FAILURE": "The registry lookup could not be completed. Please retry.",
    "REGISTRY_TIMEOUT": "The registry did not answer in time. Please retry.",
    "REGISTRY_DOWN": "The registry is unavailable right now. Please retry in a minute.",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("wrapper")
for logger in (log, logging.getLogger("uvicorn.access")):  # the second one is the server's log of every URL
    logger.addFilter(mask_log_values)

app = FastAPI(title="Registry validation API")
app.add_middleware(RequestBodyLimitMiddleware, max_body_size=MAX_BODY)  # added before guard(), so it runs inside it
http = httpx.Client()  # one pooled client for every provider call; tests replace it
LEDGER = Ledger()
SUBMISSIONS = SubmissionStore()
BREAKER = CircuitBreaker(threshold=5, cooldown=10.0)

OrgId = Annotated[str, Header(min_length=1, max_length=MAX_ID)]  # X-Org-Id, required
SubmissionId = Annotated[str | None, Header(min_length=1, max_length=MAX_ID)]  # X-Submission-Id, optional


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # keep unknown fields: replays compare every field exactly
    registration_number: str
    purpose: str | None = None  # free text: never sent to the provider, returned, logged or stored


# ---------------------------------------------------------------- errors: always our envelope, never the input
def error(code: str, message: str | None = None) -> JSONResponse:
    return envelope(code, message or MESSAGES[code])


@app.middleware("http")
async def guard(request: Request, call_next) -> Response:
    """Last line of defence around every request. A bug becomes our envelope, and we log only where it happened: the
    server would otherwise print the exception text, which can hold request data. Nothing is cached downstream."""
    request.state.deadline = time.monotonic() + TOTAL_BUDGET  # set here so that queueing for a thread counts too
    try:
        response = await call_next(request)
        if response.status_code == 413:  # the body limit answers in plain text
            response = error("MALFORMED_REQUEST", f"Invalid request: the body is larger than {MAX_BODY} bytes.")
    except Exception as exc:
        frame = exc.__traceback__
        while frame.tb_next:
            frame = frame.tb_next  # innermost frame: the line that raised
        log.error("unexpected_error type=%s at=%s:%d", type(exc).__name__,
                  os.path.basename(frame.tb_frame.f_code.co_filename), frame.tb_lineno)
        response = error("REGISTRY_FAILURE")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RequestValidationError)
def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    # exc.errors() repeats the input (maybe a registration number), so report only *where* it failed.
    where = {str(problem["loc"][0]) for problem in exc.errors()}
    log.info("rejected reason=invalid_request where=%s", ",".join(sorted(where)))
    if "header" in where:
        return error("MALFORMED_REQUEST",
                     f"Invalid request: X-Org-Id is required, and ids must have 1 to {MAX_ID} characters.")
    return error("MALFORMED_REQUEST",
                 "Invalid request: the body must be a JSON object with registration_number as a string.")


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException) -> Response:
    # FastAPI raises a plain 400, not a validation error, when it cannot even read the body (such as bytes that
    # are not UTF-8). Every other status, such as 404 and 405, keeps the framework's own answer.
    if exc.status_code != 400:
        return await http_exception_handler(request, exc)
    log.info("rejected reason=unreadable_body")
    return error("MALFORMED_REQUEST", "Invalid request: the body could not be read as JSON.")


# ---------------------------------------------------------------- asking the provider
def provider_call_id(org_id: str, submission_id: str | None, reg: str) -> str:
    """The X-Call-Id we send: one value per logical lookup, so the provider never bills us twice for it.

    The org is in it because the provider remembers keys across our whole account, and two customers may share a
    submission id. The number is in it because the provider replays by key alone: a key reused with another number
    would return the wrong company. The count of refusals is in it because the provider replays a FAILED answer too:
    without it, a submission that failed once could never succeed. Without a submission id nothing ties two requests
    together, so it is random.
    """
    if submission_id is None:
        return uuid.uuid4().hex
    return private_hash(org_id, submission_id, reg, str(SUBMISSIONS.refusals[org_id, submission_id]))


def call_provider(reg: str, call_id: str, timeout: float) -> Outcome:
    """One attempt. We log its status and timing, never its body: that can hold names and personal data."""
    started, status, content = time.monotonic(), "none", bytearray()
    try:
        with http.stream("POST", f"{PROVIDER_URL}{FETCH_PATH}", json={"brn": reg}, headers={"X-Call-Id": call_id},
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
    log.info("provider_reply http=%s elapsed_ms=%d outcome=%s",
             status, (time.monotonic() - started) * 1000, outcome.error_code or "FOUND")
    return outcome


def lookup(reg: str, call_id: str, deadline: float) -> Outcome:
    """Ask the provider, unless it is down, and try again while that can help and there is time for a fair attempt.

    Every attempt sends the same call_id. The provider's docs say to use a new one after a timeout, but it bills a
    lookup before replying: a new id would be billed again, the same id is answered for free.
    """
    if deadline - time.monotonic() < MIN_ATTEMPT:  # waiting for a duplicate in flight used up the time
        return TIMED_OUT
    if not BREAKER.allow():
        log.warning("failed_fast reason=provider_down")
        return Outcome("REGISTRY_DOWN")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        outcome = call_provider(reg, call_id, min(ATTEMPT_TIMEOUT, deadline - time.monotonic()))
        pause = RETRY_PAUSE * attempt
        time_left = deadline - time.monotonic() - pause
        if not outcome.retryable or attempt == MAX_ATTEMPTS or time_left < MIN_ATTEMPT:
            break
        time.sleep(pause)
    BREAKER.record(success=not outcome.retryable)  # any clear answer, even a rejection, means the provider is up
    return outcome


# ---------------------------------------------------------------- endpoints
def fingerprint(body: ValidateRequest, reg: str) -> str:
    """Equal for two bodies that count as the same: the normalised number, and every other field exactly as sent.
    Hashed, so the full number and the free-text purpose do not stay in memory."""
    fields = body.model_dump(exclude_unset=True)  # exclude_unset: an absent field differs from an explicit null
    return private_hash(json.dumps({**fields, "registration_number": reg}, sort_keys=True))


def look_up_and_charge(org_id: str, submission_id: str | None, reg: str,
                       deadline: float) -> tuple[JSONResponse, dict | None]:
    """Charge exactly when the answer is a success (found or NO_MATCH).
    Returns the response and, for a success, the result to remember for replays."""
    outcome = lookup(reg, provider_call_id(org_id, submission_id, reg), deadline)
    code = outcome.error_code
    if outcome.refused and submission_id is not None:
        SUBMISSIONS.refusals[org_id, submission_id] += 1  # the next try gets a new X-Call-Id
    if code not in SUCCESS_CODES:
        return error(code), None
    data = {"registration_number_masked": mask(reg), **outcome.entity} if outcome.entity else None
    result = {"error_code": code, "message": MESSAGES[code], "data": data}
    response = envelope(**result)  # built first, so nothing can fail after the charge
    LEDGER.charge(org_id, submission_id, code)
    log.info("charge_booked org=%r submission_id=%r", org_id, submission_id)
    return response, result


# Ids are logged with %r: quoted and escaped, so an id cannot fake a log field, a new line or a terminal code.
@app.post("/v1/validate")
def validate(request: Request, body: ValidateRequest, x_org_id: OrgId,
             x_submission_id: SubmissionId = None) -> JSONResponse:
    deadline = request.state.deadline
    reg = body.registration_number.strip().upper()  # normalise once; everything below uses reg
    if not REG_NUMBER.fullmatch(reg):
        log.info("rejected org=%r submission_id=%r reason=bad_format", x_org_id, x_submission_id)
        return error("MALFORMED_REQUEST")
    log.info("validate org=%r submission_id=%r reg=%s", x_org_id, x_submission_id, mask(reg))
    if x_submission_id is None:
        return look_up_and_charge(x_org_id, None, reg, deadline)[0]

    key, digest = (x_org_id, x_submission_id), fingerprint(body, reg)  # key per org: customers never share results
    decision, previous = SUBMISSIONS.claim(key, digest, deadline)
    if decision != "proceed":
        log.info("not_looked_up org=%r submission_id=%r reason=%s", x_org_id, x_submission_id, decision)
        return envelope(**previous, billed=False, replayed=True) if decision == "replay" else error(decision)
    result = None
    try:
        response, result = look_up_and_charge(x_org_id, x_submission_id, reg, deadline)
    finally:
        SUBMISSIONS.release(key, digest, result)  # finally does only this: never leave waiting requests hanging
    return response


@app.get("/v1/billing")
async def billing(x_org_id: OrgId) -> dict:  # async: only reads memory, so it needs no worker thread
    return LEDGER.statement(x_org_id)  # internal read: plain JSON, not the envelope
