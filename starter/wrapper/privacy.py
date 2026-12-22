"""What keeps customers' data out of our logs, our memory and the provider's hands."""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets

REG_NUMBER = re.compile(r"[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}")
REG_NUMBER_ANY_CASE = re.compile(REG_NUMBER.pattern, re.IGNORECASE)

# Key for private_hash(). Set HASH_SECRET in production, so that a restart keeps producing the same hashes.
HASH_SECRET = (os.environ.get("HASH_SECRET") or secrets.token_hex(32)).encode()


def mask(reg: str) -> str:
    """27BRKN2014PC481 -> 27**********481: first 2 and last 3 characters stay."""
    return reg[:2] + "*" * (len(reg) - 5) + reg[-3:]


def mask_log_values(record: logging.LogRecord) -> bool:
    """Logging filter. Customers choose their own ids and URLs, so either can contain a registration number: mask it
    here, once, for every line, instead of trusting each log call to remember."""
    if isinstance(record.args, tuple):
        record.args = tuple(REG_NUMBER_ANY_CASE.sub(lambda found: mask(found[0]), value) if isinstance(value, str)
                            else value for value in record.args)
    return True  # keep the line


def private_hash(*parts: str) -> str:
    """One-way and keyed: a plain SHA-256 of short ids or numbers can be undone by hashing every guess."""
    return hmac.new(HASH_SECRET, json.dumps(parts).encode(), hashlib.sha256).hexdigest()
