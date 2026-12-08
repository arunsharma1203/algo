"""Paper challenger must admit the matched ratio without publishing live events."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.analytics.option_sniffer_v2.v2_config import HORIZON_PAPER_MODE
from app.analytics.option_sniffer_v2.v2_service import OptionSnifferV2Service


class HorizonPaperTests(unittest.TestCase):
    def test_isolation_and_ratio(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = OptionSnifferV2Service(db_path=str(Path(tmp) / "paper.db"))
            candidate, baseline = svc.horizon_engine, svc.unified_engine
            self.assertIsNot(candidate.sim, baseline.sim)
            self.assertNotEqual(candidate.runtime_provenance["strategy_spec_hash"],
                                baseline.runtime_provenance["strategy_spec_hash"])
            evidence = dict(status="OK", vrp_ratio=1.5838, vrp_ratio_horizon_matched=1.1322)
            self.assertEqual(candidate._book_b_gate_vrp(evidence), (1.1322, "OK"))
            self.assertEqual(baseline._book_b_gate_vrp(evidence), (1.5838, "OK"))
            for missing in (None, float("nan"), 0, -1):
                self.assertIsNone(candidate._book_b_gate_vrp(dict(evidence, vrp_ratio_horizon_matched=missing))[0])
            self.assertIsNone(candidate._book_b_gate_vrp(dict(evidence, status="WARMUP"))[0])
            observer = Mock()
            svc.register_lifecycle_listener(observer)
            event = dict(run_mode=HORIZON_PAPER_MODE, event_type="PACKAGE_OPENED")
            candidate._emit_lifecycle_event(event)
            svc._dispatch_lifecycle_event(event)
            observer.assert_not_called()
            with self.assertRaises(ValueError):
                svc.store.clear_run_mode(HORIZON_PAPER_MODE)
