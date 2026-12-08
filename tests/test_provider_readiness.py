from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from services.provider_readiness import ProviderReadiness


class ProviderReadinessTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.health = ProviderReadiness(clock=lambda: self.now)

    def record(self, request, outcome, at, revision="active"):
        self.now = at
        self.health.record(revision, self.health.ticket(revision, request), outcome)
        return self.health.status(revision)

    def test_unknown_single_timeout_and_restored_positive_evidence(self):
        self.assertEqual(self.health.status("active")["state"], "unknown")
        self.assertEqual(self.record("normal", "ok", 1)["state"], "ready")
        timeout = self.record("timeout", "ambiguous", 4)
        self.assertEqual(timeout["state"], "degraded")
        self.assertFalse(timeout["sustained"])
        self.assertEqual(self.record("cancelled", "ignore", 6)["state"], "degraded")
        self.assertEqual(self.record("new-success", "ok", 15)["state"], "ready")

    def test_distinct_qualifying_requests_must_span_sustained_window(self):
        self.record("first", "terminal", 0)
        self.assertFalse(self.record("first", "terminal", 35)["sustained"])
        self.assertFalse(self.record("second", "terminal", 36)["sustained"])
        status = self.record("third", "terminal", 40)
        self.assertTrue(status["sustained"])
        self.assertEqual(status["state"], "unavailable")
        self.now = 180.0
        self.assertEqual(self.health.status("active")["state"], "unavailable",
                         "Old success cannot be reused merely because failures aged out.")
        self.assertEqual(self.record("verified", "ok", 189)["state"], "ready")

    def test_late_old_configuration_result_cannot_admit_replacement(self):
        self.record("verified", "ok", 0)
        old = self.health.ticket("active", "still-running")
        self.assertEqual(self.health.status("changed")["state"], "unknown")
        self.now = 50
        self.health.record("changed", old, "ok")
        self.assertEqual(self.health.status("changed")["state"], "unknown")
        self.assertTrue(self.health.status("changed", configured=False)["sustained"])

    def test_unrelated_failures_never_qualify_even_at_threshold(self):
        for i in range(10):
            status = self.record(str(i), "ambiguous", i * 20)
        self.assertFalse(status["sustained"])
        self.assertEqual(status["state"], "degraded")


if __name__ == "__main__":
    unittest.main()
