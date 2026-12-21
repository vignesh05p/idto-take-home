"""Registry validation API: POST /v1/validate in front of the registry provider.

Flow of one request: FastAPI checks headers and body -> normalise and format-check the number ->
one provider lookup -> map the provider's answer to our envelope.
"""

import logging
import os
import re
import time
from datetime import datetime
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from common.envelope import envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
FETCH_PATH = "/api/v3/entity/fetch"
ATTEMPT_TIMEOUT = 3.5  # seconds; the provider normally answers in under 1 s
REG_PATTERN = re.compile(r"[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}")  # always used with fullmatch()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("wrapper")

app = FastAPI(title="Registry validation API")
http = httpx.Client(timeout=ATTEMPT_TIMEOUT)  # one pooled client for every provider call; tests patch it

MESSAGES = {
    None: "Company found.",
    "NO_MATCH": "No company matches this registration number.",
    "MALFORMED_REQUEST": "registration_number is not a valid registration number.",
}

OrgId = Annotated[str, Header(min_length=1)]  # X-Org-Id, required and non-empty


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # keep unknown fields: replays compare every field exactly
    registration_number: str
    purpose: str | None = None  # free text: never sent to the provider, never returned, never logged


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
    """The provider sends CamelCase fields for companies and snake_case fields for LLPs."""
    if "EntityName" in entity:
        name, incorporated, status = entity["EntityName"], entity["IncorpDate"], entity["EntityStatus"]
    else:
        name, incorporated, status = entity["entity_name"], entity["incorp_date"], entity["entity_status"]
    return {"entity_name": name, "incorporated_on": parse_date(incorporated), "entity_status": status}


def lookup(reg: str) -> tuple[str | None, dict | None]:
    """One provider call -> (error_code, entity)."""
    started = time.monotonic()
    resp = http.post(f"{PROVIDER_URL}{FETCH_PATH}", json={"brn": reg}, timeout=ATTEMPT_TIMEOUT)
    body = resp.json()
    entity = body.get("entity")
    code, found = ("NO_MATCH", None) if entity is None else (None, read_entity(entity))
    log.info("provider_reply http=%s elapsed_ms=%d outcome=%s",
             resp.status_code, (time.monotonic() - started) * 1000, code or "FOUND")
    return code, found


@app.post("/v1/validate")
def validate(body: ValidateRequest, x_org_id: OrgId) -> JSONResponse:
    reg = body.registration_number.strip().upper()  # normalise once; everything below uses reg
    if not REG_PATTERN.fullmatch(reg):
        log.info("rejected org=%s reason=bad_format length=%d", x_org_id, len(reg))
        return envelope("MALFORMED_REQUEST", MESSAGES["MALFORMED_REQUEST"])
    log.info("validate org=%s reg=%s", x_org_id, mask(reg))
    code, entity = lookup(reg)
    data = None if entity is None else {"registration_number_masked": mask(reg), **entity}
    return envelope(code, MESSAGES[code], data)
