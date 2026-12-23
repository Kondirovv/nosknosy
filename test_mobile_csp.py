"""Regression for the production composition's global header hook."""
import importlib.util, os, sys, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parent
ORIGIN='https://nexus-stock-evotor.onrender.com'
class MobileCSP(unittest.TestCase):
    def test_production_mobile_keeps_its_own_restrictive_policy(self):
        with patch.dict(os.environ,{'NEXUS_MOBILE_CLOUD_ENABLED':'1','NEXUS_MOBILE_ORIGIN':ORIGIN,'NEXUS_STOCK_ADMIN_KEY':'synthetic-test-key-only','EVOTOR_TOKEN':'synthetic'}):
            spec=importlib.util.spec_from_file_location('nexus_stock_app',ROOT/'nexus_stock_app (3).py')
            module=importlib.util.module_from_spec(spec)
            names=['nexus_stock_history_patch','nexus_stock_catalog_v05','nexus_stock_review_v06','nexus_stock_pricing_v07']
            with patch.dict(sys.modules,{'nexus_stock_app':module}):
                for name in names:sys.modules.pop(name,None)
                spec.loader.exec_module(module)
                import nexus_stock_pricing_v07 as entry
                c=entry.app.test_client()
                page=c.get('/mobile-cloud/',base_url=ORIGIN)
                self.assertEqual(page.status_code,200)
                policy=page.headers['Content-Security-Policy']
                self.assertIn("script-src 'self'",policy)
                self.assertIn("connect-src 'self'",policy)
                self.assertIn("frame-ancestors 'none'",policy)
                self.assertNotIn('unsafe-inline',policy)
                self.assertNotIn('unsafe-eval',policy)
                self.assertEqual(page.headers['X-Frame-Options'],'DENY')
                with c.get('/mobile-cloud/cloud_adapter.js',base_url=ORIGIN) as asset:
                    self.assertEqual(asset.status_code,200)
                page.close()
                login=c.get('/login',base_url=ORIGIN)
                self.assertIn("default-src 'none'",login.headers['Content-Security-Policy'])
                self.assertNotIn("script-src 'self'",login.headers['Content-Security-Policy'])
                self.assertEqual(c.get('/mobile-cloud/v2/cache/live',base_url=ORIGIN).status_code,401)
                self.assertEqual(c.get('/mobile-cloud/v1/cache/live',base_url=ORIGIN).status_code,404)
                with patch.dict(os.environ,{'NEXUS_MOBILE_CLOUD_ENABLED':'0'}):
                    disabled=c.get('/mobile-cloud/',base_url=ORIGIN)
                    self.assertEqual(disabled.status_code,404)
                    self.assertIn("default-src 'none'",disabled.headers['Content-Security-Policy'])
if __name__=='__main__':unittest.main()
