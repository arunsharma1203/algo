"""Standalone API app: never import app.main or start its schedulers/services."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.analytics.iron_condor import service
    from app.api.iron_condor_api import router, register_paper_job
    AVAILABLE=True
except ImportError:
    AVAILABLE=False


@unittest.skipUnless(AVAILABLE,'Run using backend/venv/bin/python for FastAPI integration')
class TestIronCondorAPI(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='ic_test_api_')
        self.path=Path(self.tmp.name)/'ic_test_api.db'
        self.prev=service._SERVICE
        service._SERVICE=service.IronCondorService(str(self.path))
        app=FastAPI()
        app.include_router(router)
        self.client=TestClient(app)

    def tearDown(self):
        service._SERVICE=self.prev
        self.client.close()
        self.tmp.cleanup()

    def test_cold_get_is_readonly_and_exposes_no_live_capability(self):
        r=self.client.get('/api/iron-condor/status')
        self.assertEqual(r.status_code,200)
        self.assertFalse(self.path.exists())
        self.assertTrue(r.json()['simulation_mode'])
        self.assertFalse(r.json()['live_capable'])
        self.assertIn('by_sleeve', r.json()['portfolio'])
        self.assertIn('pin_status', r.json())
        self.assertIn('short_vol_overlap', r.json())

    def test_settings_are_strict_and_only_control_paper_entries(self):
        for body in ({'entries_enabled':'true'},{'entries_enabled':True,'simulation_mode':False}):
            self.assertEqual(self.client.post('/api/iron-condor/settings',json=body).status_code,422)
        r=self.client.post('/api/iron-condor/settings',json={'entries_enabled':False})
        self.assertEqual(r.status_code,200)
        self.assertFalse(r.json()['entries_enabled'])
        for path in ('live/arm','live/disarm','live/order','start','stop'):
            self.assertEqual(self.client.post('/api/iron-condor/'+path).status_code,404)

    def test_gateway_errors_are_503_and_exposed_in_status(self):
        class Broken:
            def snapshot(self,*args):raise RuntimeError('test feed unavailable')
        service._SERVICE.gateway=Broken()
        r=self.client.post('/api/iron-condor/scan')
        self.assertEqual(r.status_code,503)
        self.assertIn('test feed unavailable',r.json()['detail'])
        status=self.client.get('/api/iron-condor/status').json()
        self.assertIn('test feed unavailable',status['cycle_error']['message'])

    def test_job_registration_suppressed_in_test_environment(self):
        class NoScheduler:
            def add_job(self,*args,**kwargs):raise AssertionError('scheduler mutated')
        register_paper_job(NoScheduler())


if __name__=='__main__':unittest.main()
