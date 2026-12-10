"""Offline tests for dashboard authentication: cookie signing, rate limiting, role enforcement,
session invalidation and audit logging. No API calls."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import auth
from private_files import is_private
import configure
import dashboard
import harness
import issues
import pilot_log
import review
import test_pilot
import transcripts

TEST_ENV = {'DASHBOARD_SESSION_SECRET': 'x' * 32,
            # One login per role, named after it, plus a named account (sam) whose login is not a role.
            'DASHBOARD_ACCOUNTS': 'owner:owner:owner-pw,admin:admin:admin-pw,viewer:viewer:viewer-pw,sam:admin:sam-pw',
            'DASHBOARD_HOSTS': '127.0.0.1:8102,localhost:8102,testserver'}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        p = patch.object(auth, 'ACCOUNTS_FILE', Path(tmp.name) / 'accounts.json'); p.start(); self.addCleanup(p.stop)

    def test_reads_env(self):
        with patch.dict(os.environ, TEST_ENV):
            cfg = auth.read_config()
        self.assertEqual(cfg.secret, b'x' * 32)
        self.assertEqual(cfg.accounts['owner'], {'role': 'owner', 'password': 'owner-pw', 'changed': 0})
        self.assertEqual(cfg.role_of('sam'), 'admin')  # a named account: the login is not the role
        self.assertEqual(cfg.role_of('nobody'), '')
        self.assertIn('127.0.0.1:8102', cfg.allowed_hosts)

    def test_missing_secret(self):
        env = {**TEST_ENV, 'DASHBOARD_SESSION_SECRET': 'short'}
        with patch.dict(os.environ, env):
            with self.assertRaises(ValueError):
                auth.read_config()

    def test_missing_accounts_names_the_old_variables(self):
        env = {k: v for k, v in TEST_ENV.items() if k != 'DASHBOARD_ACCOUNTS'}
        with patch.dict(os.environ, {**env, 'DASHBOARD_PASSWORD_ADMIN': 'old'}, clear=True):
            with self.assertRaises(ValueError) as caught:
                auth.read_config()
        self.assertIn('set DASHBOARD_ACCOUNTS', str(caught.exception))
        self.assertIn('auth.py --set-password', str(caught.exception))  # and how to make an owner without it
        self.assertIn('DASHBOARD_PASSWORD_ADMIN', str(caught.exception))  # tells an old .env what changed

    def test_env_accounts_move_into_the_data_folder_hashed(self):
        # 10 Dec 2026: accounts are managed on the dashboard, in accounts.json; .env only seeds them.
        with patch.dict(os.environ, TEST_ENV), patch.object(auth, 'AUDIT_LOG', auth.ACCOUNTS_FILE.parent / 'audit.jsonl'):
            self.assertTrue(auth.seed_accounts())
            self.assertFalse(auth.seed_accounts())  # once only
            stored = json.loads(auth.ACCOUNTS_FILE.read_text(encoding='utf-8'))['accounts']
            self.assertEqual(sorted(stored), ['admin', 'owner', 'sam', 'viewer'])
            self.assertTrue(all(a['password'].startswith('pbkdf2-sha256.') for a in stored.values()))
            self.assertNotIn('owner-pw', auth.ACCOUNTS_FILE.read_text(encoding='utf-8'))
            self.assertTrue(is_private(auth.ACCOUNTS_FILE))
            cfg = auth.read_config()
            self.assertTrue(auth.check_password(cfg, 'owner', 'owner-pw'))  # the same password still works
        # From now on .env no longer lists the accounts: the file is used.
        with patch.dict(os.environ, {k: v for k, v in TEST_ENV.items() if k != 'DASHBOARD_ACCOUNTS'}, clear=True):
            self.assertEqual(auth.read_config().role_of('sam'), 'admin')

    def test_account_changes_and_their_safeguards(self):
        with patch.dict(os.environ, TEST_ENV), patch.object(auth, 'AUDIT_LOG', auth.ACCOUNTS_FILE.parent / 'audit.jsonl'):
            auth.add_account('Jo', 'viewer', 'a-long-password', 'a-long-password')  # stored lowercase
            self.assertEqual(auth.read_config().role_of('jo'), 'viewer')
            for change, problem in [
                    (lambda: auth.add_account('jo', 'viewer', 'a-long-password', 'a-long-password'), 'already has'),
                    (lambda: auth.add_account('kim', 'viewer', 'short', 'short'), 'at least 12'),
                    (lambda: auth.add_account('kim', 'viewer', 'a-long-password', 'another-long-one'), 'differ'),
                    (lambda: auth.add_account('k m', 'viewer', 'a-long-password', 'a-long-password'), 'lowercase'),
                    (lambda: auth.add_account('kim', 'boss', 'a-long-password', 'a-long-password'), 'role'),
                    (lambda: auth.set_role('owner', 'viewer'), 'only owner'),     # never without an owner
                    (lambda: auth.remove_account('owner'), 'only owner'),
                    (lambda: auth.set_password('nobody', 'a-long-password', 'a-long-password'), 'No such')]:
                with self.assertRaises(ValueError) as caught:
                    change()
                self.assertIn(problem, str(caught.exception))
            auth.set_role('sam', 'owner'); auth.set_role('owner', 'viewer')  # fine once someone else is an owner
            auth.remove_account('jo')
            self.assertEqual(auth.read_config().role_of('jo'), '')
            auth.set_password('sam', 'sams-new-password', 'sams-new-password')
            cfg = auth.read_config()
            self.assertTrue(auth.check_password(cfg, 'sam', 'sams-new-password'))
            self.assertFalse(auth.check_password(cfg, 'sam', 'sam-pw'))

    def test_a_reset_ends_that_accounts_sessions_only(self):
        with patch.dict(os.environ, TEST_ENV), patch.object(auth, 'AUDIT_LOG', auth.ACCOUNTS_FILE.parent / 'audit.jsonl'):
            cfg = auth.read_config()
            before = int(time.time()) - 10
            sam, owner = auth.sign_cookie(cfg, 'sam', 1, now=before), auth.sign_cookie(cfg, 'owner', 1, now=before)
            auth.set_password('sam', 'sams-new-password', 'sams-new-password')
            cfg = auth.read_config()
            self.assertIsNone(auth.read_cookie(cfg, sam, 1))           # signed in before the reset: out
            self.assertEqual(auth.read_cookie(cfg, owner, 1), 'owner')  # everyone else stays signed in
            self.assertEqual(auth.read_cookie(cfg, auth.sign_cookie(cfg, 'sam', 1), 1), 'sam')  # a new sign-in works

    def test_locked_out_owner_is_recovered_on_the_server(self):
        audit_log = auth.ACCOUNTS_FILE.parent / 'audit.jsonl'
        with patch.dict(os.environ, {k: v for k, v in TEST_ENV.items() if k != 'DASHBOARD_ACCOUNTS'}, clear=True), \
                patch.object(auth, 'AUDIT_LOG', audit_log), patch('getpass.getpass', return_value='recovery-password'), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError):
                auth.read_config()  # no accounts at all: nobody can sign in
            auth._main(['--set-password', 'Alex', '--role', 'owner'])
            cfg = auth.read_config()
            self.assertEqual(cfg.role_of('alex'), 'owner')
            self.assertTrue(auth.check_password(cfg, 'alex', 'recovery-password'))
            auth._main(['--set-password', 'alex'])  # an existing account: a new password, same role
            self.assertEqual(auth.read_config().role_of('alex'), 'owner')
            with self.assertRaises(SystemExit):
                auth._main(['--set-password'])
        self.assertIn('account_set_on_server', audit_log.read_text(encoding='utf-8'))

    def test_accounts_parsing(self):
        accounts = auth.parse_accounts(' Alex:Owner:p:with:colons , sam:admin:x ,')
        self.assertEqual(accounts, {'alex': {'role': 'owner', 'password': 'p:with:colons'},
                                    'sam': {'role': 'admin', 'password': 'x'}})
        for value, problem in [('alex:owner:', 'no password'), ('alex:reviewer:x', 'has role'),
                               ('alex:owner:x,alex:viewer:y', 'twice'), ('Al ex:owner:x', 'not a valid login'),
                               ('sam:admin:x', 'at least one owner'), (' , ', 'at least one')]:
            with self.assertRaises(ValueError, msg=value) as caught:
                auth.parse_accounts(value)
            self.assertIn(problem, str(caught.exception), value)

    def test_missing_hosts(self):
        env = {**TEST_ENV, 'DASHBOARD_HOSTS': ''}
        with patch.dict(os.environ, env):
            with self.assertRaises(ValueError):
                auth.read_config()


class CookieTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, TEST_ENV); self.env.start(); self.addCleanup(self.env.stop)
        self.cfg = auth.read_config()

    def test_round_trip(self):
        cookie = auth.sign_cookie(self.cfg, 'owner', generation=3)
        self.assertEqual(auth.read_cookie(self.cfg, cookie, generation=3), 'owner')

    def test_wrong_generation(self):
        cookie = auth.sign_cookie(self.cfg, 'owner', generation=3)
        self.assertIsNone(auth.read_cookie(self.cfg, cookie, generation=4))

    def test_expired(self):
        now = int(time.time()) - auth.SESSION_SECONDS - 10
        cookie = auth.sign_cookie(self.cfg, 'owner', generation=1, now=now)
        self.assertIsNone(auth.read_cookie(self.cfg, cookie, generation=1))

    def test_tampered_payload(self):
        cookie = auth.sign_cookie(self.cfg, 'viewer', generation=1)
        payload, sig = cookie.split('.')
        # Flip the last character of the payload: the signature no longer matches.
        bad_payload = payload[:-1] + ('a' if payload[-1] != 'a' else 'b')
        self.assertIsNone(auth.read_cookie(self.cfg, bad_payload + '.' + sig, generation=1))

    def test_wrong_secret(self):
        cookie = auth.sign_cookie(self.cfg, 'owner', generation=1)
        other = auth.AuthConfig(secret=b'y' * 32, accounts=self.cfg.accounts, allowed_hosts=self.cfg.allowed_hosts)
        self.assertIsNone(auth.read_cookie(other, cookie, generation=1))

    def test_removed_account(self):
        # A cookie stays signed after its account is taken out of DASHBOARD_ACCOUNTS; it must stop working.
        cookie = auth.sign_cookie(self.cfg, 'sam', generation=1)
        self.assertEqual(auth.read_cookie(self.cfg, cookie, generation=1), 'sam')
        fewer = auth.AuthConfig(secret=self.cfg.secret, accounts={k: v for k, v in self.cfg.accounts.items() if k != 'sam'},
                                allowed_hosts=self.cfg.allowed_hosts)
        self.assertIsNone(auth.read_cookie(fewer, cookie, generation=1))

    def test_malformed_cookie(self):
        self.assertIsNone(auth.read_cookie(self.cfg, '', generation=1))
        self.assertIsNone(auth.read_cookie(self.cfg, 'nodot', generation=1))
        self.assertIsNone(auth.read_cookie(self.cfg, '@@@.@@@', generation=1))


class PasswordHashTests(unittest.TestCase):
    def test_hashed_and_plain_passwords(self):
        # Engineering review, 7 Dec: passwords in .env may be stored as hashes.
        hashed = auth.hash_password('correct horse battery', iterations=1000)
        self.assertTrue(hashed.startswith('pbkdf2-sha256.1000.'))
        self.assertNotIn(':', hashed); self.assertNotIn(',', hashed); self.assertNotIn('$', hashed)
        accounts = auth.parse_accounts(f'owner:owner:{hashed},viewer:viewer:plain-password-1')
        cfg = auth.AuthConfig(secret=b'x' * 32, accounts=accounts, allowed_hosts={'localhost'})
        self.assertTrue(auth.check_password(cfg, 'owner', 'correct horse battery'))
        self.assertFalse(auth.check_password(cfg, 'owner', 'wrong'))
        self.assertFalse(auth.check_password(cfg, 'owner', hashed))  # the hash itself is not the password
        self.assertTrue(auth.check_password(cfg, 'viewer', 'plain-password-1'))  # plain still works
        broken = auth.AuthConfig(secret=b'x' * 32, accounts={'owner': {'role': 'owner', 'password': 'pbkdf2-sha256.x.y'}},
                                 allowed_hosts={'localhost'})
        self.assertFalse(auth.check_password(broken, 'owner', 'anything'))


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        auth.LOGIN_ATTEMPTS.clear()
        self.addCleanup(auth.LOGIN_ATTEMPTS.clear)

    def test_locks_out_after_max_failures(self):
        ip = '10.0.0.1'
        for _ in range(auth.LOGIN_MAX_FAILURES):
            self.assertTrue(auth.rate_limit_allowed(ip, now=0))
            auth.rate_limit_record(ip, success=False, now=0)
        self.assertFalse(auth.rate_limit_allowed(ip, now=0))
        # Window elapses.
        self.assertTrue(auth.rate_limit_allowed(ip, now=auth.LOGIN_WINDOW_SECONDS + 1))

    def test_success_clears(self):
        ip = '10.0.0.2'
        for _ in range(auth.LOGIN_MAX_FAILURES):
            auth.rate_limit_record(ip, success=False, now=0)
        self.assertFalse(auth.rate_limit_allowed(ip, now=0))
        auth.rate_limit_record(ip, success=True, now=0)
        self.assertTrue(auth.rate_limit_allowed(ip, now=0))


class GenerationTests(unittest.TestCase):
    def test_bump_persists_and_increments(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth, 'SESSION_GEN', Path(tmp) / 'gen'):
                self.assertEqual(auth.current_generation(), 1)
                new = auth.bump_generation()
                self.assertEqual(new, 2)
                self.assertEqual(auth.current_generation(), 2)
                self.assertTrue(is_private(Path(tmp) / 'gen'))  # 0600, or an owner-only ACL on Windows


class AuditTests(unittest.TestCase):
    def test_append_and_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth, 'AUDIT_LOG', Path(tmp) / 'audit.jsonl'):
                auth.audit('login_ok', login='owner', ip='1.2.3.4', detail='x')
                auth.audit('setting_change', login='owner', ip='1.2.3.4', key='effort', from_value='low', to_value='medium')
                entries = auth.recent_audit(10)
                self.assertEqual(len(entries), 2)
                self.assertEqual(entries[0]['action'], 'login_ok')
                self.assertEqual(entries[1]['key'], 'effort')
                self.assertTrue(is_private(Path(tmp) / 'audit.jsonl'))


class RoleCheckTests(unittest.TestCase):
    def test_hierarchy(self):
        self.assertTrue(auth.role_allows('owner', 'viewer'))
        self.assertTrue(auth.role_allows('owner', 'admin'))
        self.assertTrue(auth.role_allows('owner', 'owner'))
        self.assertTrue(auth.role_allows('admin', 'viewer'))
        self.assertFalse(auth.role_allows('admin', 'owner'))
        self.assertFalse(auth.role_allows('viewer', 'admin'))
        self.assertFalse(auth.role_allows('', 'viewer'))
        self.assertFalse(auth.role_allows('owner', 'bogus'))


class EndToEndTests(unittest.TestCase):
    """Drive the real dashboard FastAPI app through the sign-in flow and check role enforcement."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'transcripts').mkdir(); (root / 'reviews').mkdir(); (root / 'runs').mkdir()
        config = root / 'lspvoice.json'
        configure.save_config({**test_pilot.CFG, 'provider': 'anthropic', 'anthropic_model': 'claude-sonnet-5-5',
                               'effort': 'low', 'anthropic_api_key': 'sk-ant-synthetic-never-shown',
                               'transcripts': 'on'}, config)
        scenarios = root / 'scenarios.json'
        scenarios.write_text(json.dumps({'scenarios': [{'id': 'X-1', 'title': 'Example', 'tags': ['core'],
                                                        'caller': {'script': ['Hi']}}]}), encoding='utf-8')
        self.env = patch.dict(os.environ, TEST_ENV); self.env.start(); self.addCleanup(self.env.stop)
        auth.LOGIN_ATTEMPTS.clear()
        self.patches = [patch.object(configure, 'CONFIG', config),
                        patch.object(transcripts, 'FOLDER', root / 'transcripts'),
                        patch.object(review, 'FOLDER', root / 'reviews'),
                        patch.object(review, 'STATE', root / 'reviews' / 'reviewed.json'),
                        patch.object(harness, 'RUNS', root / 'runs'), patch.object(harness, 'SCENARIOS', scenarios),
                        patch.object(pilot_log, 'FEEDBACK_LOG', root / 'feedback.jsonl'),
                        patch.object(issues, 'STORE', root / 'issues.json'),
                        patch.object(dashboard, 'SETTINGS_LOG', root / 'settings-log.jsonl'),
                        patch.object(dashboard, 'PILOT_HEALTH', 'http://127.0.0.1:9/health'),
                        patch.object(auth, 'AUDIT_LOG', root / 'audit.jsonl'), patch.object(auth, 'ACCOUNTS_FILE', root / 'accounts.json'),
                        patch.object(auth, 'SESSION_GEN', root / 'session_generation')]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)
        # https:// so the Secure cookie set by /auth/login is sent back on later requests.
        self.client = TestClient(dashboard.app, base_url='https://127.0.0.1:8102')
        self.audit = root / 'audit.jsonl'

    def _login(self, login: str, password: str):
        return self.client.post('/auth/login', data={'login': login, 'password': password, 'next': '/'}, follow_redirects=False)

    def test_sign_in_sets_cookie_and_redirects(self):
        response = self._login('owner', 'owner-pw')
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['location'], '/')
        self.assertIn(auth.SESSION_COOKIE, response.cookies)
        home = self.client.get('/', follow_redirects=False)
        self.assertEqual(home.status_code, 200)

    def test_sign_in_works_over_plain_http_inside_the_vpn(self):
        # Production, 10 Dec 2026: at http://<VPN address>:8102 every sign-in landed back on the login page,
        # because the cookie was always Secure and browsers drop Secure cookies on plain HTTP.
        self.assertIn('secure', self._login('owner', 'owner-pw').headers['set-cookie'].lower())  # over HTTPS
        plain = TestClient(dashboard.app, base_url='http://127.0.0.1:8102')
        response = plain.post('/auth/login', data={'login': 'owner', 'password': 'owner-pw', 'next': '/'},
                              follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertNotIn('secure', response.headers['set-cookie'].lower())
        self.assertEqual(plain.get('/', follow_redirects=False).status_code, 200)  # the session holds
        proxied = plain.post('/auth/login', data={'login': 'owner', 'password': 'owner-pw', 'next': '/'},
                             headers={'X-Forwarded-Proto': 'https'}, follow_redirects=False)
        self.assertIn('secure', proxied.headers['set-cookie'].lower())  # HTTPS at a proxy in front

    def test_owner_manages_accounts_on_the_dashboard(self):
        self._login('owner', 'owner-pw')
        page = self.client.get('/admin').text
        self.assertIn('Add a person', page); self.assertIn('DASHBOARD_ACCOUNTS', page)  # still from .env so far
        added = self.client.post('/admin/accounts/add', data={'token': dashboard.TOKEN, 'login': 'jo', 'role': 'viewer',
                                 'password': 'jos-long-password', 'again': 'jos-long-password'}, follow_redirects=False)
        self.assertEqual((added.status_code, added.headers['location']), (303, '/admin?done=added'))
        self.assertIn('Account added.', self.client.get('/admin?done=added').text)
        self.assertNotIn('These accounts still come from', self.client.get('/admin').text)  # now in the data folder
        refused = self.client.post('/admin/accounts/remove', data={'token': dashboard.TOKEN, 'login': 'owner'})
        self.assertEqual(refused.status_code, 400); self.assertIn('only owner', refused.text)
        self.assertIn('account_added', self.audit.read_text(encoding='utf-8'))
        jo = TestClient(dashboard.app, base_url='https://127.0.0.1:8102')
        jo.post('/auth/login', data={'login': 'jo', 'password': 'jos-long-password', 'next': '/'})
        self.assertEqual(jo.get('/', follow_redirects=False).status_code, 200)
        self.assertEqual(jo.get('/admin', follow_redirects=False).status_code, 403)  # viewers can't manage accounts
        self.assertEqual(jo.post('/admin/accounts/add', data={'token': dashboard.TOKEN, 'login': 'x', 'role': 'owner',
                                 'password': 'p' * 12, 'again': 'p' * 12}).status_code, 403)
        self.client.post('/admin/accounts/remove', data={'token': dashboard.TOKEN, 'login': 'jo'})
        self.assertEqual(jo.get('/', follow_redirects=False).status_code, 303)  # removed: signed out at once

    def test_anyone_changes_their_own_password(self):
        self._login('viewer', 'viewer-pw')
        self.assertIn('Change password', self.client.get('/account/password').text)
        wrong = self.client.post('/account/password', data={'token': dashboard.TOKEN, 'current': 'nope',
                                 'password': 'a-new-long-password', 'again': 'a-new-long-password'})
        self.assertEqual(wrong.status_code, 400); self.assertIn('current password is not right', wrong.text)
        done = self.client.post('/account/password', data={'token': dashboard.TOKEN, 'current': 'viewer-pw',
                                'password': 'a-new-long-password', 'again': 'a-new-long-password'}, follow_redirects=False)
        self.assertEqual(done.status_code, 303)
        self.assertIn('Your password is changed', self.client.get('/account/password?done=yes').text)  # still signed in
        self.assertEqual(self._login('viewer', 'viewer-pw').status_code, 401)
        self.assertEqual(self._login('viewer', 'a-new-long-password').status_code, 303)

    def test_login_ignores_case_but_password_does_not(self):
        response = self._login(' Sam ', 'sam-pw')  # as typed, with a capital and spaces
        self.assertEqual(response.status_code, 303)
        self.assertIn(auth.SESSION_COOKIE, response.cookies)
        self.assertIn('<b>sam</b><span>Admin</span>', self.client.get('/').text)
        self.client.cookies.clear()
        self.assertEqual(self._login('sam', 'SAM-PW').status_code, 401)

    def test_wrong_password_returns_401(self):
        response = self._login('owner', 'nope')
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(auth.SESSION_COOKIE, response.cookies)

    def test_unauthenticated_get_redirects_to_login(self):
        home = self.client.get('/', follow_redirects=False)
        self.assertEqual(home.status_code, 303)
        self.assertTrue(home.headers['location'].startswith('/login'))

    def test_unauthenticated_post_returns_401(self):
        response = self.client.post('/settings', data={'key': 'effort', 'value': 'medium'})
        self.assertEqual(response.status_code, 401)

    def test_viewer_cannot_change_settings(self):
        self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(auth.read_config(), 'viewer', auth.current_generation()))
        # A viewer can see settings but not change them.
        self.assertEqual(self.client.get('/settings').status_code, 200)
        self.assertEqual(self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'effort', 'value': 'medium'}).status_code, 403)

    def test_knowledge_page_groups_sources_and_hides_admin_actions(self):
        for role, admin in [('viewer', False), ('owner', True)]:
            self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(auth.read_config(), role, auth.current_generation()))
            page = self.client.get('/knowledge').text
            for text in ('Always known to the assistant', 'Screen guides', 'Not used by the assistant',
                         'LSPC15mf 15.6-inch bedside terminal', '<span class="kb-id">KB-TERMINAL-LSPC15MF</span>'):
                self.assertIn(text, page, role)
            self.assertGreater(page.index('<code>development_ready</code>'), page.index('<summary>Technical details</summary>'))
            source = self.client.get('/knowledge/KB-PRICES').text
            self.assertIn('<title>LSPcare entertainment prices', source)  # the name, not the ID
            self.assertEqual('/knowledge/KB-PRICES/edit' in source, admin and dashboard.EDITING, role)
            if not admin:
                self.assertNotIn('action="/tests/run"', source)  # running tests is owner-only

    def test_technical_documents_are_for_admins_only(self):
        for role, admin in [('viewer', False), ('admin', False), ('owner', True)]:
            self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(auth.read_config(), role, auth.current_generation()))
            page = self.client.get('/docs').text
            self.assertIn('/docs/view/assistant-capabilities.md', page, role)
            self.assertEqual('Technical documents' in page, admin, role)
            self.assertEqual(self.client.get('/docs/view/staff-testing.md').status_code, 200, role)
            for name in ('home-server.md', 'technical-reference.pdf'):
                self.assertEqual(self.client.get(f'/docs/view/{name}').status_code, 200 if admin else 404, (role, name))
            self.assertEqual(self.client.get('/docs/file/technical-reference.pdf').status_code, 200 if admin else 404, role)

    def test_overview_shows_only_the_actions_the_role_may_use(self):
        for role, shown in [('viewer', False), ('admin', False), ('owner', True)]:
            self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(auth.read_config(), role, auth.current_generation()))
            page = self.client.get('/').text
            self.assertEqual('action="/reviews/run"' in page, shown, role)  # running a review is owner-only
            self.assertEqual('href="/settings">Change settings' in page, shown, role)

    def test_admin_can_triage_and_cannot_change_settings(self):
        self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(auth.read_config(), 'admin', auth.current_generation()))
        self.assertEqual(self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'effort', 'value': 'medium'}).status_code, 403)
        self.assertEqual(self.client.post('/reviews/run', data={'token': dashboard.TOKEN}).status_code, 403)
        self.assertEqual(self.client.post('/tests/run', data={'token': dashboard.TOKEN}).status_code, 403)
        # An admin can mark issues and post reviews. We don't care about the exact 200/400 here,
        # only that it isn't 403 from the role check.
        for url in ['/issues/new']:
            response = self.client.post(url, data={'token': dashboard.TOKEN, 'title': 'x'})
            self.assertNotEqual(response.status_code, 403, url)

    def test_viewer_cannot_see_accounts_page(self):
        self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(auth.read_config(), 'viewer', auth.current_generation()))
        self.assertEqual(self.client.get('/admin').status_code, 403)

    def test_accounts_page_shows_logins_and_audit(self):
        self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(auth.read_config(), 'owner', auth.current_generation()))
        page_text = self.client.get('/admin').text
        self.assertIn('owner', page_text); self.assertIn('admin', page_text); self.assertIn('viewer', page_text)
        self.assertIn('Sign everyone out', page_text)

    def test_invalidate_sessions_signs_everyone_out(self):
        cfg = auth.read_config()
        self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(cfg, 'owner', auth.current_generation()))
        before = auth.current_generation()
        response = self.client.post('/admin/invalidate-sessions', data={'token': dashboard.TOKEN}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['location'], '/login')
        self.assertEqual(auth.current_generation(), before + 1)
        # The old cookie no longer works: next GET redirects to /login. TestClient keeps the cookie, but
        # the generation has changed so the server treats it as invalid.
        self.client.cookies.set(auth.SESSION_COOKIE, auth.sign_cookie(cfg, 'owner', before))
        follow = self.client.get('/', follow_redirects=False)
        self.assertEqual(follow.status_code, 303)
        self.assertTrue(follow.headers['location'].startswith('/login'))

    def test_logout_clears_cookie(self):
        self._login('owner', 'owner-pw')
        response = self.client.post('/auth/logout', follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['location'], '/login')
        # The Set-Cookie header should expire the session cookie.
        set_cookie = response.headers.get('set-cookie', '')
        self.assertIn(auth.SESSION_COOKIE, set_cookie)

    def test_audit_records_sign_in_and_setting_change(self):
        self._login('owner', 'owner-pw')
        self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'effort', 'value': 'medium'}, follow_redirects=False)
        entries = auth.recent_audit(50)
        actions = [e['action'] for e in entries]
        self.assertIn('login_ok', actions); self.assertIn('setting_change', actions)
        change = next(e for e in entries if e['action'] == 'setting_change')
        self.assertEqual((change['key'], change['to_value']), ('effort', 'medium'))

    def test_login_page_is_public(self):
        response = self.client.get('/login')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Sign in', response.text)

    def test_next_restricted_to_same_site(self):
        response = self.client.post('/auth/login', data={'login': 'owner', 'password': 'owner-pw', 'next': 'https://evil/x'},
                                    follow_redirects=False)
        self.assertEqual(response.status_code, 303); self.assertEqual(response.headers['location'], '/')


if __name__ == '__main__':
    unittest.main()
