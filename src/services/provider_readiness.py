from __future__ import annotations

from collections import deque
from threading import RLock
import time


class ProviderReadiness:
    """Only terminal results of distinct, real configured dialogue turns count."""

    window = 120.0
    sustained_seconds = 30.0
    minimum_failures = 3
    success_ttl = 600.0

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = RLock()
        self._revision = None
        self._success = None
        self._failure = None
        self._definite = False
        self._sustained_outage = None
        self._qualifying = deque()
        self._seen = {}

    def _select(self, revision):
        if revision != self._revision:
            self._revision = revision
            self._success = self._failure = None
            self._definite = False
            self._sustained_outage = None
            self._qualifying.clear()
            self._seen.clear()

    def ticket(self, revision, request_id):
        return revision, str(request_id or ""), self._clock()

    def record(self, current_revision, attempt, outcome):
        revision, request_id, started = attempt
        with self._lock:
            self._select(current_revision)
            now = self._clock()
            self._prune(now)
            if revision != current_revision or not request_id or request_id in self._seen:
                return
            if self._success is not None and started < self._success:
                return
            self._seen[request_id] = now
            if outcome == "ok":
                self._success = now
                self._failure = None
                self._definite = False
                self._sustained_outage = None
                self._qualifying.clear()
            elif outcome == "configuration":
                self._failure = now
                self._definite = True
            elif outcome in {"terminal", "ambiguous"}:
                self._failure = now
                if outcome == "terminal":
                    self._qualifying.append(now)
                    if len(self._qualifying) >= self.minimum_failures and (
                            self._qualifying[-1] - self._qualifying[0] >= self.sustained_seconds):
                        self._sustained_outage = now
            # Ignored/cancelled/unsupported requests do not influence health.

    def _prune(self, now):
        while self._qualifying and now - self._qualifying[0] > self.window:
            self._qualifying.popleft()
        self._seen = {key: when for key, when in self._seen.items() if now - when <= self.success_ttl}

    def status(self, revision, *, configured=True):
        with self._lock:
            self._select(revision)
            now = self._clock()
            self._prune(now)
            def result(state, reason, evidence=None, age=None, sustained=False):
                return {"state": state, "reason_code": reason, "evidence": evidence,
                        "age_ms": None if age is None else int(max(0.0, age) * 1000),
                        "revision": revision, "sustained": sustained}
            if not configured or self._definite:
                return result("unavailable", "configuration", "configuration", sustained=True)
            if self._sustained_outage is not None:
                return result("unavailable", "repeated_terminal_failures", "configured_turn",
                              now - self._sustained_outage, True)
            if self._failure is not None and now - self._failure <= self.window:
                return result("degraded", "transient_or_unconfirmed_failure", "configured_turn", now - self._failure)
            if self._success is not None and now - self._success <= self.success_ttl:
                return result("ready", "verified", "configured_turn", now - self._success)
            return result("unknown", "no_recent_authoritative_evidence")
