"""Offline tests for the local dashboard: access rules, pages, settings and actions. No API calls."""
from html import unescape as html_unescape
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import auth
import call_queue
import configure
import dashboard
import flow_edit
import flows
import harness
import issues
import pilot_log
from private_files import is_private
import review
import test_pilot
import transcripts


# Fixed secret and passwords for the test environment; real values live in .env on the server.
TEST_ENV = {'DASHBOARD_SESSION_SECRET': 'x' * 32,
            # One login per role, named after it, plus a named account (sam) whose login is not a role.
            'DASHBOARD_ACCOUNTS': 'owner:owner:owner-pw,admin:admin:admin-pw,viewer:viewer:viewer-pw,sam:admin:sam-pw',
            'DASHBOARD_HOSTS': '127.0.0.1:8102,localhost:8102,testserver'}


def sign_in(client, role: str) -> None:
    """Attach a valid session cookie for `role` to the client, without going through /auth/login."""
    cookie = auth.sign_cookie(auth.read_config(), role, auth.current_generation())
    client.cookies.set(auth.SESSION_COOKIE, cookie)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'transcripts').mkdir(); (root / 'reviews').mkdir(); (root / 'runs').mkdir()
        self.config = root / 'lspvoice.json'
        configure.save_config({**test_pilot.CFG, 'provider': 'anthropic', 'anthropic_model': 'claude-sonnet-5-5',
                               'effort': 'low', 'anthropic_api_key': 'sk-ant-synthetic-never-shown',
                               'transcripts': 'on'}, self.config)
        scenarios = root / 'scenarios.json'
        scenarios.write_text(json.dumps({'scenarios': [{'id': 'X-1', 'title': 'Example', 'tags': ['core'],
                                                        'caller': {'script': ['Hi']}}]}), encoding='utf-8')
        self.env_patch = patch.dict(os.environ, TEST_ENV)
        self.env_patch.start(); self.addCleanup(self.env_patch.stop)
        auth.LOGIN_ATTEMPTS.clear()
        self.patches = [patch.object(configure, 'CONFIG', self.config), patch.object(transcripts, 'FOLDER', root / 'transcripts'),
                        patch.object(review, 'FOLDER', root / 'reviews'), patch.object(review, 'STATE', root / 'reviews' / 'reviewed.json'),
                        patch.object(harness, 'RUNS', root / 'runs'), patch.object(harness, 'SCENARIOS', scenarios),
                        patch.object(pilot_log, 'FEEDBACK_LOG', root / 'feedback.jsonl'),
                        patch.object(pilot_log, 'BUSY_LOG', root / 'busy.jsonl'),
                        patch.object(pilot_log, 'QUEUE_LOG', root / 'queue.jsonl'),
                        patch.object(call_queue, 'STATE_FILE', root / 'queue.json'),
                        patch.object(issues, 'STORE', root / 'issues.json'),
                        patch.object(dashboard, 'SETTINGS_LOG', root / 'settings-log.jsonl'),
                        patch.object(dashboard, 'PILOT_HEALTH', 'http://127.0.0.1:9/health'),
                        patch.object(auth, 'AUDIT_LOG', root / 'audit.jsonl'), patch.object(auth, 'ACCOUNTS_FILE', root / 'accounts.json'),
                        patch.object(auth, 'SESSION_GEN', root / 'session_generation')]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)
        self.client = TestClient(dashboard.app, base_url='http://127.0.0.1:8102')
        sign_in(self.client, 'owner')
        self.root = root

    def make_call(self, open_call=False):
        with patch('sys.stderr', io.StringIO()):
            t = transcripts.CallTranscript('CA' + '8' * 32, True, details={'reference': '4721', 'caller': '019',
                                                                           'version': {'code': 'abc1234'}})
            t.event('greeting', {'text': 'Hi, this is LSPcare support.'})
            t.event('caller', {'text': "It's Sam, my screen is <b>black</b>"})
            t.event('tool', {'name': 'report_problem', 'args': {'description': 'It talked over me'}, 'result': {'recorded': True}})
            if not open_call:
                t.event('closed', {'reason': 'goodbye', 'flagged': True})
        return t.path

    def call_with_usage(self):
        usage = type('U', (), {'input_tokens': 1000, 'output_tokens': 100, 'cache_read_input_tokens': 9000,
                               'cache_creation_input_tokens': 0})()
        with patch('sys.stderr', io.StringIO()) as err:
            t = transcripts.CallTranscript('CA' + '7' * 32, True, details={'reference': '5150'})
            t.event('caller', {'text': 'My screen is black'})
            t.event('usage', transcripts.usage_record('claude-sonnet-5-5', usage))
            t.event('usage', transcripts.usage_record('claude-sonnet-5-5', usage))
            t.event('tool', {'name': 'flow_confirm', 'args': {'answer': 'yes'},
                             'result': {'confirmed': True, 'result': {'ticket_logged': True, 'ticket_number': '881', 'dry_run': True}}})
            t.event('turn', {'first_word_ms': 3100, 'total_ms': 4200, 'tools': ['flow_confirm']})
            t.event('closed', {'reason': 'goodbye', 'flagged': False})
        self.assertNotIn('usage', err.getvalue())  # token lines are not printed in the pilot window
        return t.path

    def test_usage_is_recorded_and_costed(self):
        path = self.call_with_usage()
        s = transcripts.stats(transcripts.summary(path)['records'])
        self.assertEqual(s['tokens'], {'input': 2000, 'output': 200, 'cache_read': 18000, 'cache_write': 0})
        self.assertEqual(s['ticket'], {'number': '881', 'dry_run': True})
        self.assertEqual(s['first_word_avg_ms'], 3100)
        # 2000*2 + 200*10 + 18000*0.10 per million
        self.assertAlmostEqual(dashboard.usd(s['by_model']), (4000 + 2000 + 1800) / 1e6)
        page_text = self.client.get(dashboard.call_url(path.name)).text
        self.assertIn('Tokens in', page_text); self.assertIn('#881 (dry run)', page_text)
        self.assertIn('2 requests', page_text); self.assertIn('class="slow"', page_text)

    def test_calls_show_the_callers_name_grouped_by_day(self):
        self.make_call()  # the caller says "It's Sam, my screen is <b>black</b>"
        page = self.client.get('/calls').text
        self.assertIn('<th>Name</th>', page.replace('<th><a', '<th>').split('</tr>')[0] or page)
        self.assertIn('<td><b>Sam</b></td>', page)
        self.assertIn('class="day-head"', page); self.assertIn(dashboard.asset('calls.js'), page)
        self.assertIn('1 call</span>', page)
        self.assertNotIn('class="day-head"', self.client.get('/calls?sort=length').text)  # only when sorted by time
        self.assertIn('started,name,', self.client.get('/calls.csv').text.splitlines()[0])

    def test_owner_exports_calls_for_review(self):
        # 10 Dec 2026: production's calls are on engineering's VPS; the development team reviews them from this zip.
        import zipfile
        path = self.make_call()
        (self.root / 'reviews' / '20200101-090000.md').write_text('# An old review\n', encoding='utf-8')
        (self.root / 'reviews' / '29991231-090000.md').write_text('# Staff call review\n', encoding='utf-8')
        issues.STORE.write_text('{"issues": []}', encoding='utf-8')
        page = self.client.get('/calls?range=7').text
        self.assertIn('href="/calls/export.zip?range=7"', page)  # the same filters as the page
        response = self.client.get('/calls/export.zip?range=7')
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment; filename="lspvoice-calls-', response.headers['content-disposition'])
        z = zipfile.ZipFile(io.BytesIO(response.content))
        names = set(z.namelist())
        self.assertEqual(names, {f'calls/{path.stem}.txt', f'raw/{path.name}', 'calls.csv', 'reviews/29991231-090000.md',
                                 'issues.json', 'README.txt'})  # reviews from the first call's day on only
        text = z.read(f'calls/{path.stem}.txt').decode('utf-8')
        self.assertIn("It's Sam, my screen is <b>black</b>", text)    # as said, not HTML-escaped
        self.assertIn('PROBLEM REPORTED: It talked over me', text)
        self.assertEqual(z.read(f'raw/{path.name}').decode('utf-8'), path.read_text(encoding='utf-8'))
        self.assertIn('4721', z.read('calls.csv').decode('utf-8'))
        self.assertIn('Calls: 1', z.read('README.txt').decode('utf-8'))
        self.assertIn('calls_exported', (self.root / 'audit.jsonl').read_text(encoding='utf-8'))
        sign_in(self.client, 'admin')
        self.assertNotIn('Export for review', self.client.get('/calls').text)
        self.assertEqual(self.client.get('/calls/export.zip').status_code, 403)  # owners only: it holds callers' details

    def test_callers_name_from_the_ticket_or_the_greeting_answer(self):
        name = transcripts.caller_name
        for said, expected in [("It's Priya.", 'Priya'), ("Hi, it's Sam Taylor.", 'Sam Taylor'), ('Sam Taylor.', 'Sam Taylor'),
                               ('Yeah, Alex here', 'Alex'), ("Hi there, my name's Jo, my TV is broken", 'Jo'),
                               ('my screen is black', ''), ('Black screen.', ''), ('This is Royal North Shore', ''),
                               ('Yes.', '')]:
            self.assertEqual(name([{'kind': 'caller', 'text': said}]), expected, said)
        recorded = [{'kind': 'caller', 'text': 'hi'},
                    {'kind': 'tool', 'name': 'flow_record', 'args': {'values': [{'field': 'caller_name', 'value': 'Sam  Lee'}]}}]
        self.assertEqual(name(recorded), 'Sam Lee')  # what the agent recorded comes first

    def test_times_are_shown_in_the_chosen_time_zone(self):
        from zoneinfo import ZoneInfo
        with patch.object(dashboard, 'SERVER_ZONE', ZoneInfo('Australia/Adelaide')):
            self.assertEqual(dashboard.when_text('2026-12-03T16:32:00'), '2026-12-03 16:32')  # no setting: unchanged
            self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'display_timezone', 'value': 'Australia/Brisbane'})
            self.assertEqual(json.loads(self.config.read_text(encoding='utf-8'))['display_timezone'], 'Australia/Brisbane')
            self.assertEqual(dashboard.when_text('2026-12-03T16:32:00'), '2026-12-03 16:02')  # Adelaide summer time → Brisbane
            self.assertEqual(dashboard.day_of('2026-12-04T00:10:00'), '2026-12-03')  # the day follows the zone too
            self.assertEqual(dashboard.when_text('2026-12-03T05:32:00+00:00'), '2026-12-03 15:32')  # stamps with an offset
        self.assertEqual(self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'display_timezone',
                                                             'value': 'Mars/Olympus'}).status_code, 400)

    def test_call_pages_use_plain_addresses(self):
        path = self.make_call()
        listing = self.client.get('/calls').text
        self.assertIn(f'href="/calls/{path.stem}"', listing); self.assertNotIn('.jsonl"', listing)
        old = self.client.get(f'/calls/{path.name}', follow_redirects=False)
        self.assertEqual(old.status_code, 307); self.assertEqual(old.headers['location'], f'/calls/{path.stem}')
        raw = self.client.get(f'/calls/{path.stem}/raw')
        self.assertEqual(raw.status_code, 200); self.assertIn('"kind": "greeting"', raw.text)

    def test_live_feed_follows_open_call(self):
        self.assertFalse(self.client.get('/live/feed').json()['active'])
        path = self.make_call(open_call=True)
        feed = self.client.get('/live/feed').json()
        self.assertTrue(feed['active']); self.assertIn('&lt;b&gt;black&lt;/b&gt;', feed['html'])
        self.assertTrue(self.client.get('/live/feed', params={'since': feed['sig']}).json()['same'])
        # Every page shows the live panel's tab in red; the Live call page itself has no panel.
        self.assertIn('class="livebar active"', self.client.get('/calls').text)
        self.assertNotIn('id="livebar"', self.client.get('/live').text)
        with path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps({'at': '2026-11-27T10:00:00', 'kind': 'closed', 'reason': 'goodbye'}) + '\n')
        self.assertFalse(self.client.get('/live/feed').json()['active'])
        page = self.client.get('/calls').text
        self.assertIn('class="livebar"', page); self.assertIn(dashboard.asset('livebar.js'), page)
        self.assertNotIn('href="/live"', page.split('<main>')[0])  # no longer an item in the navigation

    def test_several_calls_in_progress(self):
        with patch('sys.stderr', io.StringIO()):
            calls = []
            for ref, sid in (('1111', '1'), ('2222', '2'), ('3333', '3')):
                t = transcripts.CallTranscript('CA' + sid * 32, True, details={'reference': ref, 'caller': '0' + sid + sid})
                t.event('caller', {'text': f'Caller {ref} speaking'})
                calls.append(t.path)
        feed = self.client.get('/live/feed').json()
        self.assertEqual(feed['active'], 3)
        for ref in ('1111', '2222', '3333'):
            self.assertIn(f'Ref {ref}', feed['html'])  # one button per call in progress
        self.assertEqual(feed['call'], calls[-1].stem)  # the newest is followed unless another is chosen
        self.assertIn('Caller 3333 speaking', feed['html'])
        chosen = self.client.get('/live/feed', params={'call': calls[0].stem}).json()
        self.assertEqual(chosen['call'], calls[0].stem); self.assertIn('Caller 1111 speaking', chosen['html'])
        self.assertNotIn('Caller 3333 speaking', chosen['html'])
        page = self.client.get('/calls').text
        self.assertIn('3 calls in progress', page); self.assertIn('class="lb-count">3<', page)
        self.assertIn('3 calls are in progress', self.client.get('/').text)
        self.assertEqual(page.count('● live'), 3)

    def test_callers_waiting_in_the_queue_and_callbacks(self):
        q = call_queue.CallQueue()
        q.join('CA' + '1' * 32, '019'); q.join('CA' + '2' * 32, '432')
        q.write(6, 6)
        page = self.client.get('/calls').text
        self.assertIn('class="lb-waiting">2 waiting<', page)
        feed = self.client.get('/live/feed').json()
        self.assertEqual(feed['waiting'], 2)
        self.assertIn('2 callers waiting', feed['html']); self.assertIn('1. …019', feed['html'])
        pilot_log.record_queue('joined', '019', 0); pilot_log.record_queue('answered', '019', 75)
        pilot_log.record_queue('joined', '432', 0); pilot_log.record_queue('callback', '432', 190, number='+61412555432')
        pilot_log.record_queue('callback_ticket', '432', 190, ticket='4512')
        overview = html_unescape(self.client.get('/').text)
        self.assertIn('Today 2 callers waited in the queue: 1 answered, 0 hung up while waiting, 1 asked for a callback. Longest wait 3:10.', overview)
        self.assertIn('<b>+61412555432</b>', overview)  # the owner sees the number to call back
        self.assertIn('#4512', overview)  # and the ticket logged for it
        sign_in(self.client, 'viewer')
        viewer = self.client.get('/').text
        self.assertNotIn('+61412555432', viewer); self.assertIn('…432', viewer)
        # A queue file the agent stopped updating is not shown as callers waiting.
        state = json.loads((self.root / 'queue.json').read_text(encoding='utf-8'))
        state['updated'] = '2026-01-01T00:00:00'
        (self.root / 'queue.json').write_text(json.dumps(state), encoding='utf-8')
        self.assertEqual(self.client.get('/live/feed').json()['waiting'], 0)

    def test_callers_turned_away_as_busy_are_counted(self):
        self.assertNotIn('all our lines are busy', self.client.get('/').text)
        pilot_log.record_busy('019', 6); pilot_log.record_busy('432', 6)
        self.assertEqual(len(pilot_log.read_busy()), 2)
        self.assertIn('2 callers heard "all our lines are busy" today (2 in the last 7 days)', html_unescape(self.client.get('/').text))

    def test_reviews_page_lists_calls_with_their_findings(self):
        path = self.make_call()  # reported by the caller, not reviewed yet
        page = self.client.get('/reviews').text
        self.assertIn('Caller reported</b> “It talked over me”', page); self.assertIn('not reviewed', page)
        self.assertIn('Review 1 new call<', page)
        review._save_state({path.name: {'at': '2026-11-27T09:00:00', 'reference': '4721', 'flagged': True, 'reviewed': '2026-11-27T11:00:00',
                                        'issues': ['Read-back: the location was not <read> back', 'no_card_numbers']}})
        page = self.client.get('/reviews').text
        self.assertIn('<b>Read-back</b> the location was not &lt;read&gt; back', page)  # criterion and reason, escaped
        self.assertIn('<b>no_card_numbers</b></div>', page)
        self.assertIn('2 possible issues', page); self.assertIn('Review 0 new calls<', page)
        self.assertIn('Every call has been reviewed.', self.client.get('/reviews?show=pending').text)
        self.assertIn('2026-11-27 11:00', self.client.get('/reviews?show=all').text)
        report = review.FOLDER / '20261127-110000.md'
        report.write_text('# Staff call review 2026-11-27 11:00\n', encoding='utf-8')
        self.assertIn('href="/reviews?file=20261127-110000.md"', self.client.get('/reviews').text)
        self.assertIn('<h2>Staff call review 2026-11-27 11:00</h2>', self.client.get('/reviews?file=20261127-110000.md').text)

    def test_docs_are_listed_and_only_known_files_served(self):
        docs = Path(self.tmp.name) / 'repo' / 'docs'; docs.mkdir(parents=True)
        (docs / 'guide.md').write_text('# Staff guide\n\nHow to test.\n\n| A | B |\n|---|---|\n| 1 | <x> |\n', encoding='utf-8')
        (docs / 'ref.pdf').write_bytes(b'%PDF-1.4 synthetic')
        (docs / 'page.html').write_text('<script>alert(1)</script>', encoding='utf-8')
        with patch.object(dashboard, 'REPO', docs.parent):
            index = self.client.get('/docs').text
            self.assertIn('Staff guide', index); self.assertIn('Test scenarios', index)
            view = self.client.get('/docs/view/guide.md').text
            self.assertIn('<th>A</th>', view); self.assertIn('&lt;x&gt;', view)
            pdf = self.client.get('/docs/file/ref.pdf')
            self.assertEqual(pdf.headers['content-type'], 'application/pdf')
            self.assertTrue(pdf.headers['content-disposition'].startswith('inline'))
            self.assertEqual(self.client.get('/docs/file/page.html').headers['content-security-policy'], 'sandbox')
            for url in ['/docs/view/..%2F..%2Flspvoice.json', '/docs/file/missing.pdf', '/docs/view/lspvoice.json']:
                self.assertEqual(self.client.get(url).status_code, 404, url)
        scenarios = self.client.get('/docs/scenarios?tag=core').text
        self.assertIn('X-1', scenarios); self.assertIn('Scripted caller', scenarios)

    def test_only_allowed_host_names_are_served(self):
        # An unknown Host is rejected before the session check runs.
        self.assertEqual(TestClient(dashboard.app, base_url='http://evil.example').get('/').status_code, 403)
        # A listed Host still requires a signed-in session.
        other = TestClient(dashboard.app, base_url='http://localhost:8102')
        self.assertEqual(other.get('/knowledge', follow_redirects=False).status_code, 303)
        sign_in(other, 'owner')
        self.assertEqual(other.get('/knowledge').status_code, 200)

    def test_stylesheets_and_scripts_are_public_versioned_files(self):
        anon = TestClient(dashboard.app, base_url='http://127.0.0.1:8102', follow_redirects=False)
        # The sign-in page needs its stylesheets before anyone is signed in.
        login = anon.get('/login').text
        for name in ('dashboard.css', 'login.css'):
            self.assertIn(dashboard.asset(name), login)
            response = anon.get(dashboard.asset(name))
            self.assertEqual(response.status_code, 200)
            self.assertIn('text/css', response.headers['content-type'])
        # Every signed-in page links the shared sheet; the version changes with the file's contents.
        self.assertRegex(dashboard.asset('dashboard.css'), r'^/static/dashboard\.css\?v=[0-9a-f]{10}$')
        self.assertIn(f'<link rel="stylesheet" href="{dashboard.asset("dashboard.css")}">', self.client.get('/settings').text)
        self.assertIn(dashboard.asset('overview.js'), self.client.get('/').text)
        self.assertIn(dashboard.asset('live.js'), self.client.get('/live').text)
        self.assertNotIn('<style>', self.client.get('/settings').text)
        # Only files in static/ are served, and only at an allowed Host.
        for path in ('/static/..%2fdashboard.py', '/static/%2e%2e/dashboard.py', '/static/nope.css'):
            self.assertEqual(anon.get(path).status_code, 404, path)
        self.assertEqual(anon.get('/static/../dashboard.py').status_code, 303)  # resolved to /dashboard.py: sign in first
        self.assertEqual(TestClient(dashboard.app, base_url='http://evil.example').get('/static/dashboard.css').status_code, 403)

    def test_every_page_renders_and_never_shows_secrets(self):
        path = self.make_call()
        for url in ['/', '/calls', '/calls?show=attention', f'/calls/{path.stem}', '/reports', '/reviews', '/tests',
                    '/flows', '/settings', '/knowledge', '/live', '/issues', '/issues?status=all', '/live/feed', '/docs', '/docs/scenarios',
                    '/docs/view/testing.md', '/docs/view/issue-register.csv', '/docs/view/technical-reference.pdf']:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertNotIn('sk-ant-synthetic', response.text, url)
            self.assertNotIn(test_pilot.CFG['auth_token'], response.text, url)
        detail = self.client.get(f'/calls/{path.stem}').text
        self.assertIn('&lt;b&gt;black&lt;/b&gt;', detail)  # caller text is escaped
        self.assertIn('Problem reported: It talked over me', detail)
        self.assertIn('Not answering calls', self.client.get('/').text)

    def test_paths_cannot_escape_their_folders(self):
        for url in ['/calls/..%2Flspvoice.json', '/calls/nothing.jsonl', '/calls/nothing', '/calls/..%2Flspvoice/raw', '/tests/..%2F..%2Fprivate-config', '/tests/20261126', '/reviews?file=../x.md']:
            self.assertIn(self.client.get(url).status_code, (403, 404), url)

    def test_actions_need_the_token(self):
        self.assertEqual(self.client.post('/settings', data={'key': 'effort', 'value': 'medium'}).status_code, 403)
        self.assertEqual(self.client.post('/reviews/run', data={}).status_code, 403)
        self.assertEqual(self.client.post('/tests/run', data={'token': 'wrong'}).status_code, 403)

    def test_settings_saved_privately_and_validated(self):
        ok = self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'effort', 'value': 'medium'}, follow_redirects=False)
        self.assertEqual(ok.status_code, 303)
        saved = json.loads(self.config.read_text(encoding='utf-8'))
        self.assertEqual(saved['effort'], 'medium'); self.assertEqual(saved['auth_token'], test_pilot.CFG['auth_token'])
        self.assertTrue(is_private(self.config))
        for key, value in [('tickets', 'sometimes'), ('auth_token', 'x'), ('effort', 'max')]:
            if key == 'effort':
                self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'thinking', 'value': 'between_tools'})
            bad = self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': key, 'value': value})
            self.assertEqual(bad.status_code, 400, key)
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8'))['effort'], 'medium')

    def test_settings_grouped_confirmed_logged_and_undone(self):
        saved = lambda: json.loads(self.config.read_text(encoding='utf-8'))
        start = saved().get('tickets', '')
        text = self.client.get('/settings').text
        for heading in ['AI model', 'Conversation and tickets', 'Voice and speech', 'Staff pilot']:
            self.assertIn(f'<h2>{heading}</h2>', text)
        self.assertIn('placeholder="default: 56bWURjYFHyYyVf490Dp"', text)  # defaults come from the voice agent
        # Going live with tickets needs a second, explicit click; nothing is saved before it.
        ask = self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'tickets', 'value': 'live'})
        self.assertEqual(ask.status_code, 200); self.assertIn('real Zoho Desk tickets', ask.text)
        self.assertIn('name="confirm" value="yes"', ask.text)
        self.assertEqual(saved().get('tickets', ''), start)
        done = self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'tickets', 'value': 'live', 'confirm': 'yes'},
                                follow_redirects=False)
        self.assertEqual(done.status_code, 303); self.assertEqual(saved()['tickets'], 'live')
        log = dashboard.settings_log()
        self.assertEqual((log[-1]['key'], log[-1]['old'], log[-1]['new']), ('tickets', start, 'live'))
        self.assertTrue(is_private(dashboard.SETTINGS_LOG))
        history = self.client.get('/settings').text
        self.assertIn('Change history', history); self.assertIn('Undo', history)
        # Undo puts the old value back (going back to dry run needs no confirmation) and is logged too.
        self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'tickets', 'value': start})
        self.assertEqual(saved().get('tickets', ''), start); self.assertEqual(len(dashboard.settings_log()), 2)
        # Harmless changes save straight away; saving the same value logs nothing.
        self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'call_reference', 'value': 'off'})
        self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'call_reference', 'value': 'off'})
        self.assertEqual(saved()['call_reference'], 'off'); self.assertEqual(len(dashboard.settings_log()), 3)
        self.assertIsNone(dashboard.setting_risk('tickets', 'live', 'dry_run'))
        self.assertIsNone(dashboard.setting_risk('tickets', '', 'dry_run'))  # default is already dry_run
        self.assertTrue(dashboard.setting_risk('transcripts', 'on', 'off'))

    def test_flows_page_explains_the_flow_for_people(self):
        page = self.client.get('/flows').text
        self.assertIn('class="flowchart"', page)
        for text in ('no: fix a detail,', 'can&#39;t log it: apologise,', 'Understand the problem', 'Checks with the caller',
                     'Done by the system', 'must be an Australian mobile or landline number', 'Bed or Device ID'):
            self.assertIn(text, page)
        self.assertIn("Just to confirm: you&#39;re Sam Taylor at Royal North Shore Hospital, bed 5 E C 0 1 0 1", page)
        # Field names and the assistant's instructions are only under Technical details.
        technical = page.index('<summary>Technical details</summary>')
        self.assertGreater(page.index('<code>callback_number</code>'), technical)
        view = dashboard.flow_view_data(flows.load_flows()['log_ticket'])
        self.assertIn('Location or Bed or Device ID', view['collects'])
        self.assertEqual([n['kind'] for n in view['chart']['nodes']], ['start', 'collect', 'collect', 'collect', 'confirm', 'action', 'end'])

    def test_knowledge_list_cuts_descriptions_whole(self):
        import shutil
        import knowledge
        lib = self.root / 'knowledge'
        shutil.copytree(knowledge.LIBRARY, lib, ignore=shutil.ignore_patterns('archive'))
        registry = json.loads((lib / 'registry.json').read_text(encoding='utf-8'))
        registry['entries'][0]['description'] = 'x' * 157 + ' & <more>'  # the cut falls inside the escaped &amp;
        (lib / 'registry.json').write_text(json.dumps(registry), encoding='utf-8')
        with patch.object(dashboard, 'LIBRARY', lib):
            page = self.client.get('/knowledge').text
        self.assertIn('x' * 157 + ' &amp; </div>', page)  # 160 characters, then escaped
        self.assertNotIn('&am<', page)

    def test_knowledge_edit_preview_and_save(self):
        import shutil
        import knowledge
        lib = self.root / 'knowledge'
        shutil.copytree(knowledge.LIBRARY, lib, ignore=shutil.ignore_patterns('archive'))
        with patch.object(dashboard, 'LIBRARY', lib):
            self.assertIn('href="/knowledge/KB-PRICES"', self.client.get('/knowledge').text)
            view = self.client.get('/knowledge/KB-PRICES').text
            self.assertIn('✓ verified', view); self.assertIn('/knowledge/KB-PRICES/edit', view)
            form = self.client.get('/knowledge/KB-PRICES/edit').text
            version = re.search(r'name="version" value="([^"]+)"', form).group(1)
            text = (lib / 'content' / 'prices-and-concessions.md').read_text(encoding='utf-8') + 'Test line <b>.\n'
            data = {'token': dashboard.TOKEN, 'version': version, 'text': text, 'description': '', 'role': 'Product owner',
                    'note': 'Added a test line'}
            self.assertEqual(self.client.post('/knowledge/KB-PRICES/preview', data={**data, 'token': 'x'}).status_code, 403)
            preview = self.client.post('/knowledge/KB-PRICES/preview', data=data).text
            self.assertIn('Checked on a copy', preview); self.assertIn('+Test line &lt;b&gt;.', preview)
            self.assertEqual((lib / 'content' / 'prices-and-concessions.md').read_text(encoding='utf-8'), text[:-len('Test line <b>.\n')])
            bad = self.client.post('/knowledge/KB-PRICES/preview', data={**data, 'role': 'Jane Smith 0412'}).text
            self.assertIn('by role', bad); self.assertIn('Test line &lt;b&gt;.', bad)  # the edit is kept for fixing
            done = self.client.post('/knowledge/KB-PRICES/save', data=data, follow_redirects=False)
            self.assertEqual(done.status_code, 303)
            self.assertIn('Saved as version', self.client.get(done.headers['location']).text)
            self.assertIn('Test line', knowledge.Library(lib).system_text())
            again = self.client.post('/knowledge/KB-PRICES/save', data=data).text  # stale version
            self.assertIn('changed since you opened it', again)
            self.assertEqual(self.client.get('/knowledge/..%2Fregistry').status_code, 404)

    def test_flow_edit_preview_and_save(self):
        import shutil
        import flows
        folder = self.root / 'flows'
        shutil.copytree(flows.FLOWS_DIR, folder, ignore=shutil.ignore_patterns('archive'))
        with patch.object(dashboard, 'FLOWS_DIR', folder):
            self.assertIn('/flows/log_ticket/edit', self.client.get('/flows').text)
            form = self.client.get('/flows/log_ticket/edit').text
            self.assertIn('name="step.location.instruction"', form); self.assertIn('Use the JSON below', form)
            data = {'token': dashboard.TOKEN, 'version': flows.load_flows(folder)['log_ticket']['version'],
                    'role': 'Product owner', 'note': 'Clearer wording',
                    'step.contact.instruction': 'Ask for their name <b>, then a callback number.'}
            self.assertEqual(self.client.post('/flows/log_ticket/preview', data={**data, 'token': 'x'}).status_code, 403)
            preview = self.client.post('/flows/log_ticket/preview', data=data).text
            self.assertIn('Checked exactly as the voice agent checks flows', preview)
            self.assertIn('Ask for their name &lt;b&gt;, then a callback number.', preview)
            proposed = re.search(r'<textarea name="json" hidden>(.*?)</textarea>', preview, re.S).group(1)
            import html
            # Making a required detail optional is refused, and the form comes back with the error.
            refused = self.client.post('/flows/log_ticket/preview', data={**data, 'field.callback_number.present': '1',
                                                                                    'field.callback_number.optional': '1'}).text
            self.assertIn('callback_number', refused); self.assertIn('Preview and check', refused)
            broken = self.client.post('/flows/log_ticket/preview', data={**data, 'use_json': '1', 'json': '{not json'}).text
            self.assertIn('The JSON is not valid', broken); self.assertIn('{not json', broken)
            saved = self.client.post('/flows/log_ticket/save', data={'token': dashboard.TOKEN, 'version': data['version'], 'role': 'Product owner',
                                                                    'note': 'Clearer wording', 'json': html.unescape(proposed)},
                                     follow_redirects=False)
            self.assertEqual(saved.status_code, 303)
            after = self.client.get(saved.headers['location']).text
            self.assertIn('restart the agent', after); self.assertIn('v' + flow_edit.bump(data['version']), after)
            self.assertEqual(flows.load_flows(folder)['log_ticket']['steps'][2]['instruction'], 'Ask for their name <b>, then a callback number.')
            self.assertEqual(self.client.get('/flows/nope/edit').status_code, 404)
            self.assertEqual(self.client.get('/flows/..%2F..%2Fx/edit').status_code, 404)

    def test_editing_off_on_a_server(self):
        path = self.make_call()
        issues.sync()
        with patch.object(dashboard, 'EDITING', False):
            for url in ['/knowledge/KB-PRICES/edit', '/flows/log_ticket/edit']:
                self.assertEqual(self.client.get(url).status_code, 403, url)
            for url in ['/knowledge/KB-PRICES/preview', '/knowledge/KB-PRICES/save', '/flows/log_ticket/save',
                        f'/calls/{path.stem}/scenario']:
                self.assertEqual(self.client.post(url, data={'token': dashboard.TOKEN}).status_code, 403, url)
            self.assertNotIn('/knowledge/KB-PRICES/edit', self.client.get('/knowledge/KB-PRICES').text)
            self.assertNotIn('/flows/log_ticket/edit', self.client.get('/flows').text)
            self.assertNotIn('Make test scenario</button>', self.client.get(f'/calls/{path.stem}').text)
            self.assertEqual(self.client.get('/settings').status_code, 200)  # settings and the rest still work

    def test_container_environment(self):
        import os
        import subprocess
        import sys
        env = {**os.environ, 'LSPVOICE_RUNS_DIR': str(self.root / 'runs-elsewhere')}
        out = subprocess.run([sys.executable, '-c', 'import harness; print(harness.RUNS.name)'],
                             capture_output=True, text=True, env=env, cwd=str(Path(dashboard.__file__).parent), timeout=60)
        self.assertEqual(out.stdout.split()[-1:], ['runs-elsewhere'], out.stderr)
        # The code version comes from VERSION, which git archive fills in (images are built from it).
        version = self.root / 'VERSION'
        version.write_text('$Format:%H$\n', encoding='utf-8')
        self.assertEqual(pilot_log.release_version(version), '')  # a checkout: git gives the version
        version.write_text('6a07164c0ffee0123456789abcdef0123456789a\n', encoding='utf-8')
        self.assertEqual(pilot_log.release_version(version), '6a07164')
        self.assertEqual(pilot_log.release_version(self.root / 'missing'), '')

    def test_call_becomes_scenario(self):
        path = self.make_call()
        response = self.client.post(f'/calls/{path.stem}/scenario', data={'token': dashboard.TOKEN}, follow_redirects=False)
        self.assertEqual(response.status_code, 303); self.assertIn('made=CALL-4721', response.headers['location'])
        ids = [s['id'] for s in json.loads(harness.SCENARIOS.read_text(encoding='utf-8'))['scenarios']]
        self.assertEqual(ids, ['X-1', 'CALL-4721'])

    def test_test_run_command_is_bounded(self):
        started = []
        with patch.object(dashboard, 'start_job', side_effect=lambda title, command: started.append(command) or 'job1'):
            self.client.post('/tests/run', data={'token': dashboard.TOKEN, 'selection': 'tag:core', 'repeat': '9',
                                                 'budget': '5', 'thinking': 'between_tools'}, follow_redirects=False)
            bad = self.client.post('/tests/run', data={'token': dashboard.TOKEN, 'only': 'HW-01; rm -rf'})
        command = started[0]
        self.assertEqual(command[command.index('--budget') + 1], '1.0')
        self.assertEqual(command[command.index('--repeat') + 1], '3')
        self.assertIn('--tag', command); self.assertIn('thinking=between_tools', command)
        self.assertEqual(bad.status_code, 400)

    def review_finding(self, path, *texts):
        review._save_state({path.name: {'at': '2026-11-27T10:00:00', 'reference': '4721', 'flagged': True,
                                        'issues': list(texts), 'reviewed': '2026-11-27T10:05:00'}})

    def test_issues_flow_from_review_to_verified(self):
        path = self.make_call()
        self.review_finding(path, 'Asks one clear question at a time: asked two questions in one turn')
        with patch('sys.stderr', io.StringIO()):
            t = transcripts.CallTranscript('CA' + '6' * 32, True, details={'reference': '9001'})
            t.event('closed', {'reason': 'goodbye'})
        review._save_state({**review._load_state(), t.path.name: {'reference': '9001', 'issues': [
            'Asks one clear question at a time: again two questions'], 'reviewed': '2026-11-27T10:06:00'}})
        listing = self.client.get('/issues').text  # syncs: one issue per review finding
        self.assertIn('ISS-001', listing); self.assertIn('ISS-002', listing); self.assertIn('Recurring themes', listing)
        self.assertIn('<span class="count"', listing)  # new-issue badge in the sidebar
        self.assertIn('ISS-001', self.client.get(dashboard.call_url(path.name)).text)
        self.client.get('/issues')  # a second sync adds nothing
        self.assertEqual(len(issues.load()['issues']), 2)

        self.assertEqual(self.client.post('/issues/ISS-001', data={'status': 'open'}).status_code, 403)
        made = self.client.post('/issues/ISS-001/scenario', data={'token': dashboard.TOKEN}, follow_redirects=False)
        self.assertEqual(made.status_code, 303)
        issue = issues.get(issues.load(), 'ISS-001')
        self.assertEqual(issue['scenario'], 'CALL-4721')
        scenario = json.loads(harness.SCENARIOS.read_text(encoding='utf-8'))['scenarios'][-1]
        self.assertIn('Does not repeat this problem: Asks one clear question at a time', scenario['judge'])

        self.client.post('/issues/ISS-001', data={'token': dashboard.TOKEN, 'status': 'fixed', 'category': 'rule or prompt',
                                                  'scenario': 'CALL-4721', 'note': 'tightened the rule'})
        issue = issues.get(issues.load(), 'ISS-001')
        self.assertEqual((issue['status'], issue['category']), ('fixed', 'rule or prompt'))
        self.assertTrue(issue['fixed_in']); self.assertIn('note: tightened the rule', issue['history'][-1]['change'])
        self.assertEqual(issues.verification(issue, {})['state'], 'not run')
        later = (issue['fixed_at'][:10] + ' 23:59')
        self.assertEqual(issues.verification(issue, {'CALL-4721': [(True, later)]})['state'], 'verified')
        self.assertEqual(issues.verification(issue, {'CALL-4721': [(False, later)]})['state'], 'failing')
        self.assertEqual(issues.verification(issue, {'CALL-4721': [(True, '2000-01-01 00:00')]})['state'], 'waiting')
        # 1 Dec: two runs in the same minute, one passed and one failed; the newest-listed one decided.
        mixed = issues.verification(issue, {'CALL-4721': [(True, later), (False, later)]})
        self.assertEqual(mixed['state'], 'failing'); self.assertIn('1 of 2 runs failed', mixed['text'])
        self.assertEqual(issues.verification(issue, {'CALL-4721': [(True, later), (True, later)]})['state'], 'verified')

        bulk = self.client.post('/issues/bulk', data={'token': dashboard.TOKEN, 'ids': ['ISS-002'], 'status': 'dismissed',
                                                      'note': 'duplicate of ISS-001'}, follow_redirects=False)
        self.assertEqual(bulk.status_code, 303)
        self.assertEqual(issues.get(issues.load(), 'ISS-002')['status'], 'dismissed')
        self.assertEqual(self.client.post('/issues/bulk', data={'token': dashboard.TOKEN, 'ids': ['ISS-999'],
                                                                'status': 'open'}).status_code, 404)
        self.assertEqual(self.client.post('/issues/ISS-001', data={'token': dashboard.TOKEN, 'scenario': 'NOPE'}).status_code, 400)

    def test_manual_issues_reports_and_export(self):
        path = self.make_call()
        pilot_log.FEEDBACK_LOG.write_text(json.dumps({'at': '2026-11-27T11:00:00', 'reference': '4721', 'caller': '019',
                                                      'call': '888888', 'description': 'It talked over me'}) + '\n', encoding='utf-8')
        added = self.client.post('/issues/new', data={'token': dashboard.TOKEN, 'title': 'Voice too fast <b>',
                                                      'reference': '4721', 'category': 'voice'}, follow_redirects=False)
        self.assertEqual(added.status_code, 303)
        listing = self.client.get('/issues').text
        self.assertIn('Voice too fast &lt;b&gt;', listing); self.assertIn('It talked over me', listing)
        found = {i['source']: i for i in issues.load()['issues']}
        self.assertEqual(found['report']['call_file'], path.name); self.assertEqual(found['manual']['call_file'], path.name)
        self.assertIn('Show the conversation', self.client.get(f"/issues/{found['report']['id']}").text)
        for bad in [{'title': ''}, {'title': 'x', 'reference': '12'}, {'title': 'x', 'category': 'nonsense'}]:
            self.assertEqual(self.client.post('/issues/new', data={'token': dashboard.TOKEN, **bad}).status_code, 400, bad)
        csv_text = self.client.get('/issues.csv')
        self.assertTrue(csv_text.headers['content-disposition'].startswith('attachment'))
        self.assertIn('Voice too fast <b>', csv_text.text)
        self.assertTrue(is_private(issues.STORE))
        for url in ['/issues/ISS-999', '/issues/..%2Fx', '/issues/nothing']:
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def write_run(self, name, outcomes, version=None, cost=0.10, first=1500, skipped=()):
        """outcomes: scenario id -> list of passed flags (one per repeat)."""
        results = []
        for sid, flags in outcomes.items():
            for n, ok in enumerate(flags, 1):
                results.append({'id': sid, 'title': f'Title {sid}', 'repeat': n, 'passed': ok, 'cost': 0.01,
                                'checks': [{'check': 'said_none', 'passed': ok, 'detail': '' if ok else 'said "bed number"'}],
                                'verdicts': [], 'run': {'transcript': [], 'tools': [], 'finish': None, 'error': None, 'turns': [{'first_word_ms': first, 'total_ms': first + 500}]}})
        settings = {'started': f'{name[:4]}-{name[4:6]}-{name[6:8]} {name[9:11]}:{name[11:13]}', 'model': 'claude-sonnet-5-5',
                    'effort': 'low', 'thinking': None, 'judge_model': 'claude-haiku-5-5', 'budget': 0.5}
        if version:
            settings['version'] = version
        folder = harness.RUNS / name; folder.mkdir()
        (folder / 'results.json').write_text(json.dumps({'settings': settings, 'cost': cost, 'usage': {}, 'skipped': list(skipped),
                                                         'results': results}), encoding='utf-8')

    def test_compare_runs(self):
        v1 = {'code': 'aaa1111', 'prompt': 'p1', 'knowledge': 'k1'}
        self.write_run('20261127-090000', {'A-1': [True], 'B-1': [False], 'C-1': [True], 'D-1': [False], 'E-1': [True]}, v1)
        self.write_run('20261127-100000', {'A-1': [True], 'B-1': [True], 'C-1': [False], 'D-1': [False, True], 'F-1': [True]},
                       {**v1, 'prompt': 'p2'}, cost=0.08, first=1200)
        c = harness.compare_runs(*(json.loads((harness.RUNS / n / 'results.json').read_text(encoding='utf-8'))
                                   for n in ('20261127-090000', '20261127-100000')))
        changes = {r['id']: r['change'] for r in c['rows']}
        self.assertEqual(changes, {'A-1': 'still passing', 'B-1': 'fixed', 'C-1': 'broke', 'D-1': 'fixed',
                                   'E-1': 'only before', 'F-1': 'only after'})
        self.assertEqual(c['rows'][0]['id'], 'C-1')  # regressions first
        self.assertEqual(c['changed'], [('prompt', 'p1', 'p2')])
        self.assertEqual(c['shared'], {'count': 4, 'a': 2, 'b': 2})  # A,B,C,D: A+C pass before; A+B after (D mixed)
        self.assertEqual(next(r for r in c['rows'] if r['id'] == 'D-1')['b']['state'], 'mixed')

        page_text = self.client.get('/tests/compare').text  # defaults: previous run vs newest
        self.assertIn('▼ broke', page_text); self.assertIn('▲ fixed', page_text)
        self.assertIn('<code>p1</code> → <code>p2</code>', page_text)
        self.assertIn('did not cover the same scenarios', page_text)
        self.assertIn('name="only" value="C-1"', page_text)  # re-run button covers what still fails
        self.assertIn('/tests/compare?a=20261127-090000&b=20261127-100000', self.client.get('/tests/20261127-100000').text)
        self.assertIn('name="a"', self.client.get('/tests').text)
        self.assertEqual(self.client.get('/tests/compare?a=20261127-090000&b=20261127-090000').status_code, 400)
        self.assertEqual(self.client.get('/tests/compare?a=..%2F..&b=20261127-090000').status_code, 404)

    def test_trends(self):
        from datetime import date
        self.call_with_usage()  # today: 1 call, first word 3.1 s, costed
        self.make_call()        # today: 1 call, no timing or tokens
        self.write_run(datetime_name := date.today().strftime('%Y%m%d') + '-090000', {'A-1': [True], 'B-1': [False]})
        rows, runs = dashboard.calls(), dashboard.harness_runs()
        data, tests = dashboard.trends(rows, runs, 14)
        self.assertEqual(len(data), 14); self.assertEqual(data[-1]['day'], date.today())
        self.assertEqual((data[-1]['calls'], data[-1]['first_ms'], data[-1]['costed']), (2, 3100, 1))
        self.assertAlmostEqual(data[-1]['cost'], (4000 + 2000 + 1800) / 1e6)
        self.assertEqual(data[0]['calls'], 0); self.assertIsNone(data[0]['first_ms'])
        self.assertEqual([(t['name'], t['rate']) for t in tests], [(datetime_name, 0.5)])
        page_text = self.client.get('/?days=30').text
        for text in ['Calls per day', 'Average time to first word', 'AI cost per call', 'Test pass rate', '50%',
                     'class="spark"', 'Daily figures as a table', 'href="/?days=90"']:
            self.assertIn(text, page_text)
        self.assertEqual(self.client.get('/?days=7').status_code, 200)  # unknown ranges fall back to 14 days
        self.assertIsNone(dashboard.spark_data([('a', None, '')], 'line', str))  # drawn as "No data in this period yet."

    def test_calls_filters_sorting_and_pages(self):
        slow = self.call_with_usage()   # ref 5150: ticket #881, first word 3.1 s, costed, ended goodbye
        plain = self.make_call()         # ref 4721: "black" screen, reported, ended goodbye
        with patch('sys.stderr', io.StringIO()):
            t = transcripts.CallTranscript('CA' + '5' * 32, True, details={'reference': '6006', 'version': {'code': 'new1234'}})
            t.event('caller', {'text': 'What channels are there?'})
            t.event('closed', {'reason': 'clinical'})
        refs = lambda url: re.findall(r'<b>(\d{4})</b>', self.client.get(url).text)
        self.assertEqual(sorted(refs('/calls')), ['4721', '5150', '6006'])
        self.assertEqual(refs('/calls?q=channels'), ['6006'])         # words said in the call
        self.assertEqual(refs('/calls?q=5150'), ['5150'])
        self.assertEqual(refs('/calls?ticket=yes'), ['5150'])
        self.assertEqual(sorted(refs('/calls?ticket=no')), ['4721', '6006'])
        self.assertEqual(refs('/calls?speed=slow'), ['5150'])
        self.assertEqual(refs('/calls?ended=clinical'), ['6006'])
        self.assertEqual(refs('/calls?version=new1234'), ['6006'])
        self.assertEqual(refs('/calls?show=reported'), ['4721'])
        self.assertEqual(refs('/calls?range=today&start=2000-01-01'), refs('/calls?range=today'))
        self.assertEqual(refs('/calls?end=2000-01-01'), [])
        self.assertEqual(refs('/calls?sort=first&dir=desc')[0], '5150')
        self.assertEqual(refs('/calls?sort=cost&dir=asc')[-1], '5150')  # the only costed call sorts last when ascending
        page_text = self.client.get('/calls?ticket=no').text
        self.assertIn('<b>2</b> of 3 calls', page_text); self.assertIn('href="/calls.csv?ticket=no"', page_text)
        with patch.object(dashboard, 'PAGE_SIZE', 1):
            first, second = self.client.get('/calls').text, self.client.get('/calls?page=2').text
            self.assertIn('page 1 of 3', first); self.assertIn('page 2 of 3', second)
            self.assertIn('href="/calls?page=2"', first)
            self.assertIn('page 3 of 3', self.client.get('/calls?page=99').text)
        csv_text = self.client.get('/calls.csv?ticket=yes').text.splitlines()
        self.assertEqual(len(csv_text), 2); self.assertIn('5150', csv_text[1]); self.assertIn('881', csv_text[1])
        self.assertEqual(self.client.get('/calls?q=<script>').status_code, 200)
        self.assertNotIn('<script>"', self.client.get('/calls?q=<script>').text)

    def test_markdown_renderer_escapes(self):
        html = dashboard.markdown('# Title\n- item <script>\n```\ncode <x>\n```\n**bold**')
        self.assertIn('<h2>Title</h2>', html); self.assertIn('&lt;script&gt;', html); self.assertIn('code &lt;x&gt;', html)
        self.assertIn('<b>bold</b>', html)
        html = dashboard.markdown('1. one\n2. two\n\n[safe](flows.md) [bad](javascript:alert(1)) *it*\n\n| a | b |\n|---|---|\n| <i> | 2 |')
        self.assertIn('<ol>\n<li>one</li>', html); self.assertIn('href="/docs/view/flows.md"', html)
        self.assertNotIn('javascript:', html.replace('bad', '')); self.assertIn('<i>it</i>', html)
        self.assertIn('<td>&lt;i&gt;</td>', html)

    def test_each_role_sees_only_the_actions_it_may_use(self):
        """Viewer, admin (a named account, sam) and owner: a form for an action the role can't use is
        hidden, not shown only to fail with 403. The routes check the role as well."""
        path = self.make_call()
        issues.add('Example issue')
        owner_only = ['action="/reviews/run"', 'action="/tests/run"', 'action="/settings"']
        admin_and_up = ['action="/issues/bulk"', 'action="/issues/new"', 'name="ids"', 'Review this call', 'Turn into a test']
        for login, label in [('viewer', 'Viewer'), ('sam', 'Admin'), ('owner', 'Owner')]:
            sign_in(self.client, login)
            pages = ''.join(self.client.get(url).text for url in ['/reviews', '/tests', '/settings', '/issues', f'/calls/{path.stem}'])
            for marker in owner_only:
                self.assertEqual(marker in pages, login == 'owner', (login, marker))
            for marker in admin_and_up:
                self.assertEqual(marker in pages, login != 'viewer', (login, marker))
            self.assertIn(f'<b>{login}</b><span>{label}</span>', self.client.get('/').text)  # the sidebar badge
            self.assertEqual(self.client.get('/admin').status_code, 200 if login == 'owner' else 403, login)
        accounts = self.client.get('/admin').text  # still signed in as the owner
        self.assertIn('<h1>Accounts</h1>', accounts)
        self.assertIn('<tr><td>sam</td>', accounts)
        self.assertIn('aria-label="Role for sam"', accounts)  # each account's role can be changed here
        self.assertNotIn('sam-pw', accounts)  # passwords are never shown
        sign_in(self.client, 'sam')
        refused = self.client.post('/settings', data={'token': dashboard.TOKEN, 'key': 'effort', 'value': 'medium'})
        self.assertEqual(refused.status_code, 403)
        self.assertIn('needs the Owner role', refused.text)


if __name__ == '__main__':
    unittest.main()
