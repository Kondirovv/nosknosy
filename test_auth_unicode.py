import importlib.util
import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).parent
IPHONE = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1'
HTTPS = 'https://nexus-test.invalid'

class AuthUnicodeTests(unittest.TestCase):
    def make_app(self, expected):
        self.enterContext(patch.dict(os.environ, {'NEXUS_STOCK_ADMIN_KEY': expected, 'EVOTOR_TOKEN': 'synthetic-not-a-real-token'}))
        source = runpy.run_path(str(ROOT / 'nexus_stock_app (3).py'))
        return source, source['app'].test_client()

    def test_correct_ascii_special_symbols(self):
        _, c = self.make_app('test-!@#$%&+[]')
        r = c.post('/login', data={'key': 'test-!@#$%&+[]'}, base_url=HTTPS)
        self.assertEqual(r.status_code, 302)
        self.assertIn('/dashboard', r.location)
        self.assertIn('Secure',r.headers['Set-Cookie'])
        self.assertIn('HttpOnly',r.headers['Set-Cookie'])
        self.assertIn('SameSite=Strict',r.headers['Set-Cookie'])

    def test_correct_unicode_iphone(self):
        _, c = self.make_app('Тестовый-Пароль!€🐾')
        r = c.post('/login', data={'key':'Тестовый-Пароль!€🐾'}, base_url=HTTPS, headers={'User-Agent':IPHONE})
        self.assertEqual(r.status_code,302)
        self.assertIn('/dashboard',r.location)
        with c.session_transaction(base_url=HTTPS) as s: self.assertIs(s.get('nexus_stock_logged_in'), True)

    def test_wrong_unicode_against_ascii_iphone(self):
        _, c = self.make_app('test-only-ASCII!')
        r = c.post('/login', data={'key':'ошибка🐾'},base_url=HTTPS,headers={'User-Agent':IPHONE})
        self.assertEqual(r.status_code,200)
        self.assertIn('Неверный'.encode(), r.data)
        self.assertNotIn('ошибка🐾'.encode(),r.data)
        with c.session_transaction(base_url=HTTPS) as s: self.assertNotIn('nexus_stock_logged_in',s)

    def test_wrong_unicode_against_unicode(self):
        _, c = self.make_app('Правильный!🐾')
        for bad in ['Правильный!?','правильный!🐾','Правильный!🐾 ','', 'Правильный!']:
            with self.subTest(bad=repr(bad)):
                r=c.post('/login',data={'key':bad},base_url=HTTPS)
                self.assertEqual(r.status_code,200)
                self.assertIn('Неверный'.encode(),r.data)
                with c.session_transaction(base_url=HTTPS) as s: self.assertNotIn('nexus_stock_logged_in',s)

    def test_no_key_configured_cannot_login(self):
        _, c=self.make_app('')
        r=c.post('/login',data={'key':''},base_url=HTTPS)
        self.assertEqual(r.status_code,200)
        self.assertIn('Неверный'.encode(),r.data)
        with c.session_transaction(base_url=HTTPS) as s: self.assertNotIn('nexus_stock_logged_in',s)

    def test_api_wrong_unicode_header_rejected(self):
        src,_=self.make_app('test-secret')
        with src['app'].test_request_context('/api/stores',headers={'X-Nexus-Key':'ошибка'}):
            self.assertEqual(src['_authorize']()[1],401)

    def test_api_unicode_exact_header_and_session(self):
        src,_=self.make_app('Секрет!€')
        with src['app'].test_request_context('/api/stores',headers={'X-Nexus-Key':'Секрет!€'}):
            self.assertIsNone(src['_authorize']())
        with src['app'].test_request_context('/api/stores',headers={'X-Nexus-Key':'неверно'}):
            from flask import session
            session['nexus_stock_logged_in']=True
            self.assertIsNone(src['_authorize']())

    def test_standalone_legacy_header_rejected(self):
        self.enterContext(patch.dict(os.environ,{'NEXUS_STOCK_ADMIN_KEY':'test-secret','EVOTOR_TOKEN':'synthetic'}))
        src=runpy.run_path(str(ROOT/'nexus_stock_app.py'))
        with src['app'].test_request_context('/api/stores',headers={'X-Nexus-Key':'ошибка'}):
            self.assertEqual(src['_authorize']()[1],401)

    def test_wrong_unicode_csrf_returns_403(self):
        self.enterContext(patch.dict(os.environ,{'NEXUS_STOCK_ADMIN_KEY':'synthetic','EVOTOR_TOKEN':'synthetic'}))
        spec=importlib.util.spec_from_file_location('nexus_stock_app',ROOT/'nexus_stock_app (3).py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{'nexus_stock_app':module}):
            for name in ['nexus_stock_history_patch','nexus_stock_catalog_v05','nexus_stock_review_v06','nexus_stock_pricing_v07']:
                sys.modules.pop(name,None)
            spec.loader.exec_module(module)
            import nexus_stock_pricing_v07 as entry
            import nexus_stock_review_v06 as review
            with patch.object(review,'_api',side_effect=AssertionError('invalid csrf must not reach backend')):
                c=entry.app.test_client()
                self.assertEqual(c.post('/login',data={'key':'synthetic'},base_url=HTTPS).status_code,302)
                with c.session_transaction(base_url=HTTPS) as s: s['nexus_review_csrf']='synthetic-csrf'
                r=c.post('/review/test-id',data={'csrf':'ошибка🐾','review_status':'checked'},base_url=HTTPS)
                self.assertEqual(r.status_code,403)

if __name__ == '__main__': unittest.main()
