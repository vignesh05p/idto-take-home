"""What the wrapper remembers between requests: charges, finished submissions and the provider's health.

In memory, so one process only; production needs a database. Every class has a lock because FastAPI runs our
endpoints in a thread pool, so requests really do run at the same time.
"""

import threading
import time
from collections import Counter, defaultdict
from decimal import Decimal

PRICE = Decimal("6.00")  # INR per charged validation; Decimal because floats cannot hold money exactly


def money(amount: Decimal) -> str:
    return f"{amount:.2f}"  # the API shows money as strings with two decimals


class Ledger:
    """Charges per org, in order."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._charges: dict[str, list[dict]] = defaultdict(list)

    def charge(self, org_id: str, submission_id: str | None, error_code: str | None) -> None:
        with self._lock:
            self._charges[org_id].append({"submission_id": submission_id, "error_code": error_code, "amount": PRICE})

    def statement(self, org_id: str) -> dict:
        with self._lock:
            charges = list(self._charges.get(org_id, ()))  # .get(): asking about an unknown org must not create it
        return {"org_id": org_id, "currency": "INR", "total": money(sum((c["amount"] for c in charges), Decimal(0))),
                "charges": [{**c, "amount": money(c["amount"])} for c in charges]}


class SubmissionStore:
    """Remembers successful results per (org_id, submission_id), so a repeat is replayed and not charged again.

    Errors are never remembered: a repeat after an error is a fresh attempt. A repeat that arrives while the
    first request is still running waits for it, then replays its success or, if it failed, tries again itself.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._done: dict[tuple[str, str], tuple[str, dict]] = {}  # key -> (fingerprint, result)
        self._running: dict[tuple[str, str], tuple[threading.Event, str]] = {}  # key -> (finished, fingerprint)
        # How often the provider answered FAILED. Needs no lock: only the request that claimed a key touches its count.
        self.refusals: Counter[tuple[str, str]] = Counter()

    def claim(self, key: tuple[str, str], fingerprint: str, deadline: float) -> tuple[str, dict | None]:
        """Returns ("proceed", None), ("replay", result) or (error_code, None). After "proceed", call release().
        `deadline` (time.monotonic) ends the wait: duplicates that fail one after another could queue for minutes."""
        while True:
            with self._lock:
                if key in self._done:
                    done_fingerprint, result = self._done[key]
                    return ("replay", result) if done_fingerprint == fingerprint else ("SUBMISSION_CONFLICT", None)
                if key not in self._running:
                    self._running[key] = (threading.Event(), fingerprint)
                    return "proceed", None
                finished, running_fingerprint = self._running[key]
            if running_fingerprint != fingerprint:
                return "SUBMISSION_CONFLICT", None  # assumption: no need to wait to know the bodies differ
            # Wait without holding the lock, or the first request could never release().
            if not finished.wait(max(0.0, deadline - time.monotonic())):
                return "REGISTRY_TIMEOUT", None
            # Loop: the first request either stored a success (we replay) or failed (we proceed ourselves).

    def release(self, key: tuple[str, str], fingerprint: str, result: dict | None) -> None:
        with self._lock:
            finished, _ = self._running.pop(key)
            if result is not None:  # successes only
                self._done[key] = (fingerprint, result)
        finished.set()  # wake every request waiting on this id


class CircuitBreaker:
    """Stops calling a provider that is down, so customers get an instant answer instead of an 11 s wait.

    After `threshold` failed lookups in a row it refuses calls. Every `cooldown` seconds it lets one lookup through
    as a test: a success closes it again, a failure keeps it open.
    """

    def __init__(self, threshold: int, cooldown: float) -> None:
        self._lock = threading.Lock()
        self._threshold, self._cooldown = threshold, cooldown
        self._failures = 0
        self._next_test = 0.0  # time.monotonic(); only used while open

    def allow(self) -> bool:
        with self._lock:
            if self._failures < self._threshold:
                return True
            if time.monotonic() < self._next_test:
                return False
            self._next_test = time.monotonic() + self._cooldown  # this caller is the test; the others keep waiting
            return True

    def record(self, success: bool) -> None:
        with self._lock:
            self._failures = 0 if success else self._failures + 1
            self._next_test = time.monotonic() + self._cooldown
