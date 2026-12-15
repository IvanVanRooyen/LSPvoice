"""Local signed transport/tool tests. No paid model/phone request."""
import asyncio
import contextlib
import io
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator
import app
import conversation
import configure
from configure import validate_url
from private_files import is_private

CFG={'account_sid':'AC'+'1'*32,'auth_token':'synthetic-auth-token',
     'openai_api_key':'synthetic-never-sent','model':'gpt-6.1-terra',
     'public_base':'https://pilot.example.invalid'}


class FakeStream:
    def __init__(self, text='', calls=()):self.text=text;self.calls=calls
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    def __aiter__(self):return self.events()
    async def events(self):
        if self.text:yield SimpleNamespace(type='response.output_text.delta',delta=self.text)
    async def get_final_response(self):return SimpleNamespace(output=list(self.calls))


class FakeClient:
    def __init__(self, responses):self.answers=list(responses);self.requests=[];self.responses=self
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    def stream(self,**kwargs):self.requests.append(kwargs);return self.answers.pop(0)


class PilotTests(unittest.TestCase):
    def setUp(self):
        app.sessions.clear()
        app.queue=app.call_queue.CallQueue()
        self.patch=patch.object(app,'config',return_value=CFG);self.patch.start();self.addCleanup(self.patch.stop)
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup);self.private=Path(folder.name)
        for target,name,value in ((app.pilot_log,'BUSY_LOG','busy.jsonl'),(app.pilot_log,'QUEUE_LOG','queue.jsonl'),
                                  (app.call_queue,'STATE_FILE','queue.json')):
            p=patch.object(target,name,self.private/value);p.start();self.addCleanup(p.stop)
        self.client=TestClient(app.app)
        self.sid='CA'+'2'*32

    def post(self,path,extra=None):
        data={'AccountSid':CFG['account_sid'],'CallSid':self.sid,**(extra or {})}
        sig=RequestValidator(CFG['auth_token']).compute_signature(CFG['public_base']+path,data)
        return self.client.post(path,data=data,headers={'X-Twilio-Signature':sig})

    def begin(self):
        response=self.post('/voice');self.assertEqual(response.status_code,200)
        relay=fromstring(response.text).find('Connect/ConversationRelay')
        self.assertEqual(relay.attrib['url'],'wss://pilot.example.invalid/relay')
        return relay.find('Parameter').attrib['value']

    def ws(self):
        sig=RequestValidator(CFG['auth_token']).compute_signature(CFG['public_base']+'/relay',{})
        return self.client.websocket_connect('/relay',headers={'X-Twilio-Signature':sig})

    def setup(self,ws,nonce):
        ws.send_json({'type':'setup','accountSid':CFG['account_sid'],'callSid':self.sid,
                      'customParameters':{'nonce':nonce}})

    def closing(self,ws):
        """The closing words in the agent's voice; once Twilio says they have played, the relay ends. Returns them."""
        message=ws.receive_json()
        self.assertEqual((message['type'],message['last']),('text',True))
        ws.send_json({'type':'info','name':'agentSpeaking','value':'off'})
        self.assertEqual(ws.receive_json()['type'],'end')
        return message['token']

    def test_the_voice_says_lspcare_as_letters(self):
        # 3 Dec: the voice ran "LSPcare" together ("LS care"). Only what is spoken changes.
        self.assertEqual(app.for_voice("Thanks for calling LSPcare. LSPcare's line"), "Thanks for calling L S P care. L S P care's line")
        relay = fromstring(self.post('/voice').text).find('Connect/ConversationRelay')
        self.assertIn('L S P care', relay.attrib['welcomeGreeting']); self.assertNotIn('LSPcare', relay.attrib['welcomeGreeting'])
        self.assertIn('L S P care', self.post('/end').text)
        self.assertIn('LSPcare', app.WELCOME)  # transcripts and history keep the name as written

    def test_long_numbers_are_said_in_groups(self):
        # 3 Dec: ticket numbers were read out too fast; grouped digits make the voice pause.
        self.assertEqual(app.for_voice('The number is 3 7 2 0 1 8.'), 'The number is 3 7 2, 0 1 8.')
        self.assertEqual(app.for_voice('ticket 372018'), 'ticket 3 7 2, 0 1 8')
        self.assertEqual(app.for_voice('on 0400123456'), 'on 0 4 0 0, 1 2 3, 4 5 6')
        for unchanged in ('$27.50 for 3 days', 'bed 5EC0101', '0 4 1 2, 3 4 5, 6 7 8', 'reference 4 7 2 1', 'at 10:30 in 2026'):
            self.assertEqual(app.for_voice(unchanged), unchanged)

    def test_draining_sends_new_calls_to_the_fallback(self):
        # Engineering review, 7 Dec: deploy.sh drains first, so no call starts between its idle check and the restart.
        with patch.object(app, 'DRAIN_FILE', self.private / 'draining'):
            (self.private / 'draining').touch()
            self.assertEqual(self.post('/voice').status_code, 503)  # Twilio plays the fallback URL on a 5xx
            self.assertFalse(app.sessions)
            asyncio.run(app.clear_drain())  # the agent clears it when it starts
            self.assertFalse((self.private / 'draining').exists())
            self.assertIn('ConversationRelay', self.post('/voice').text)

    def test_call_text_can_be_kept_out_of_the_log(self):
        folder = self.private / 'transcripts'
        with patch.dict('os.environ', {'LSPVOICE_LOG_CALL_TEXT': 'off'}), contextlib.redirect_stderr(io.StringIO()) as err:
            t = app.transcripts.CallTranscript('CA' + '5' * 32, True, folder=folder)
            t.event('caller', {'text': 'My name is Sam Taylor'})
        self.assertEqual(err.getvalue(), '')
        self.assertIn('Sam Taylor', t.path.read_text(encoding='utf-8'))  # the transcript keeps it
        with contextlib.redirect_stderr(io.StringIO()) as err:
            app.transcripts.CallTranscript('CA' + '6' * 32, True, folder=folder).event('caller', {'text': 'Hello'})
        self.assertIn('Hello', err.getvalue())  # on by default (staff testing)

    def test_health_names_the_service_lspvoice(self):
        self.assertEqual(self.client.get('/health').json()['service'], 'lspvoice')
        self.assertEqual(self.client.get('/health').json()['version'], app.pilot_log.CODE_VERSION)  # deploy.sh checks it
        self.assertEqual(app.configure.SERVICE if hasattr(app, 'configure') else configure.SERVICE, 'lspvoice')
        # Production, 10 Dec 2026: an unreadable bed list made /health crash with a 500; it now says what is wrong.
        with patch.object(app.inventory,'summary',side_effect=__import__('static_inventory').InventoryError('Inventory file cannot be read')):
            health=self.client.get('/health')
        self.assertEqual(health.status_code,200)
        self.assertEqual(health.json()['inventory'],{'active':False,'error':'Inventory file cannot be read'})
        self.assertEqual(health.json()['service'],'lspvoice')

    def test_invalid_signature_and_wrong_account_rejected(self):
        self.assertEqual(self.client.post('/voice',data={}).status_code,403)
        self.assertEqual(self.post('/voice',{'AccountSid':'AC-other'}).status_code,403)
        self.assertFalse(app.sessions)

    def fill_lines(self):
        for n in range(app.MAX_CALLS):
            self.sid = 'CA' + str(n) * 32
            self.assertIn('ConversationRelay', self.post('/voice').text)

    def test_six_calls_at_once_then_lines_busy_with_the_queue_off(self):
        self.fill_lines()
        self.assertEqual(app.MAX_CALLS, 6)
        self.sid = 'CA' + '9' * 32
        with patch.object(app, 'config', return_value={**CFG, 'queue': 'off'}):
            self.assertIn('all our lines are busy', self.post('/voice', {'From': '+61400000123'}).text)
        self.assertEqual(app.pilot_log.read_busy()[0]['caller'], '123')  # counted on the dashboard
        self.assertEqual(len(app.sessions), 6)

    def test_seventh_caller_waits_in_the_queue_and_gets_the_next_free_line(self):
        self.fill_lines()
        self.sid = 'CA' + 'a' * 32
        joined = fromstring(self.post('/voice', {'From': '+61400000123'}).text).find('Enqueue')
        self.assertEqual(joined.text, 'lspcare-support')
        self.assertEqual(joined.attrib['waitUrl'], 'https://pilot.example.invalid/queue/wait')
        self.assertEqual(len(app.sessions), 6)
        hold = self.post('/queue/wait', {'QueuePosition': '1', 'QueueSid': 'QU' + '1' * 32, 'QueueTime': '2'}).text
        self.assertIn("You're number 1 in the queue", hold); self.assertIn('<Play>', hold)
        self.assertIn('Thanks for waiting', self.post('/queue/wait', {'QueuePosition': '1', 'QueueSid': 'QU' + '1' * 32}).text)
        # Nobody jumps the queue: while anyone waits, a new caller waits too, even with a line free.
        app.sessions['CA' + '0' * 32]['relay_closed'] = app.time.monotonic()  # a call has ended
        self.sid = 'CA' + 'b' * 32
        self.assertIsNotNone(fromstring(self.post('/voice').text).find('Enqueue'))
        moved = []
        with patch.object(app, 'dequeue', lambda cfg, queue_sid, call_sid, url: moved.append((queue_sid, call_sid, url))):
            asyncio.run(app.serve_queue())
        self.assertEqual(moved, [('QU' + '1' * 32, 'CA' + 'a' * 32, 'https://pilot.example.invalid/voice')])  # longest wait first
        self.assertEqual(list(app.queue.waiting), ['CA' + 'b' * 32])
        self.assertEqual(app.lines_in_use(), 6)  # the freed line is kept for the caller being moved
        self.sid = 'CA' + 'a' * 32
        self.assertIn('ConversationRelay', self.post('/voice').text)  # their turn: the normal greeting
        state = app.call_queue.read_state()
        self.assertEqual([w['position'] for w in state['waiting']], [2])
        self.assertEqual([e['kind'] for e in app.pilot_log.read_queue()], ['joined', 'joined', 'answered'])
        self.sid = 'CA' + 'b' * 32
        self.assertEqual(self.post('/queue/left', {'QueueResult': 'hangup', 'QueueTime': '40'}).text.count('busy'), 1)
        self.assertEqual(app.pilot_log.read_queue()[-1]['kind'], 'gave_up'); self.assertFalse(app.queue.waiting)

    def test_waiting_caller_can_ask_for_a_callback(self):
        self.fill_lines()
        self.sid = 'CA' + 'c' * 32
        self.post('/voice', {'From': '+61412555019'})
        wait = {'QueuePosition': '1', 'QueueSid': 'QU' + '1' * 32, 'From': '+61412555019'}
        self.post('/queue/wait', wait)
        app.queue.waiting[self.sid]['since'] -= app.call_queue.OFFER_AFTER + 1
        # The choice is asked outside the queue: leave, then a key press as ordinary call TwiML.
        self.assertIsNotNone(fromstring(self.post('/queue/wait', wait).text).find('Leave'))
        self.assertIsNone(app.queue.front())  # not moved to a line while hearing the choice
        app.sessions['CA' + '0' * 32]['relay_closed'] = app.time.monotonic()  # a line frees up meanwhile
        with patch.object(app, 'dequeue', side_effect=AssertionError('not while hearing the choice')):
            asyncio.run(asyncio.wait_for(app.serve_queue(), 2))
        offer = fromstring(self.post('/queue/left', {'QueueResult': 'leave', 'From': '+61412555019'}).text)
        self.assertIn('press 2', offer.find('Gather/Say').text)
        self.assertTrue(offer.find('Redirect').text.endswith('/queue/rejoin'))  # no key: keep waiting
        self.assertIn(self.sid, app.queue.waiting)  # still in line
        back = fromstring(self.post('/queue/choice', {'Digits': '1', 'From': '+61412555019'}).text)
        self.assertEqual(back.find('Enqueue').text, 'lspcare-support')
        self.assertEqual(app.queue.front(), self.sid)  # same place in the queue
        self.assertIn("You're number", self.post('/queue/wait', wait).text)  # offered once per OFFER_AFTER
        app.queue.waiting[self.sid]['since'] -= app.call_queue.OFFER_AFTER
        self.post('/queue/wait', wait); self.post('/queue/left', {'QueueResult': 'leave', 'From': '+61412555019'})
        made = []
        async def fake_callback(cfg, desk, phone, waited, hospital, call_sid):
            made.append((phone, hospital, call_sid)); return '4512'
        # A stand-in for the private inventory, which the repository (and the server's test run) doesn't have.
        with patch.object(app.tickets, 'create_callback', fake_callback),                 patch.object(app, 'served', return_value=[('Royal North Shore Hospital', 'RNS')]):
            bye = self.post('/queue/choice', {'Digits': '2', 'From': '+61412555019'}).text
        self.assertIn('call you back', bye); self.assertNotIn(self.sid, app.queue.waiting)
        callback = [e for e in app.pilot_log.read_queue() if e['kind'] == 'callback'][-1]
        self.assertEqual(callback['number'], '+61412555019')
        self.assertGreaterEqual(callback['waited'], 2 * app.call_queue.OFFER_AFTER)
        # The ticket for the support team is logged in the background, just after the goodbye.
        self.assertEqual(made, [('+61412555019', 'Royal North Shore Hospital', self.sid)])
        self.assertEqual(app.pilot_log.read_queue()[-1]['ticket'], '4512')

    def test_callback_ticket_follows_the_tickets_setting(self):
        sent = []
        class Desk:
            def create_ticket(self, body): sent.append(body); return {'ticket_number': '7781'}
        cfg = {**CFG, 'tickets': 'live', 'ticket_subject_prefix': '[TEST] '}
        number = asyncio.run(app.tickets.create_callback(cfg, Desk(), '+61412555019', 200, 'Royal North Shore Hospital', 'CA1'))
        self.assertEqual(number, '7781')
        body = sent[0]
        self.assertEqual((body['subject'], body['priority'], body['phone']),
                         ('[TEST] Callback request from the call queue', 'High', '+61412555019'))
        self.assertIn('<b>Waited:</b> 3:20', body['description'])
        self.assertIsNone(asyncio.run(app.tickets.create_callback({**cfg, 'tickets': 'off'}, Desk(), '+61412555019', 1, '', 'CA2')))
        with patch.object(app.tickets, 'DRY_RUN_LOG', self.private / 'dry.jsonl'):
            self.assertTrue(asyncio.run(app.tickets.create_callback({**cfg, 'tickets': 'dry_run'}, Desk(), '+61412555019', 1, '', 'CA3')).startswith('DRY-'))
        self.assertEqual(len(sent), 1)

    def test_calls_at_once_is_a_setting(self):
        with patch.object(app, 'config', return_value={**CFG, 'max_calls': '1'}):
            self.sid = 'CA' + '1' * 32
            self.assertIn('ConversationRelay', self.post('/voice').text)
            self.sid = 'CA' + '2' * 32
            self.assertIn('Enqueue', self.post('/voice').text)  # the second caller waits: a queue test with two phones
        cfg = {}
        with self.assertRaises(ValueError): configure.apply_setting(cfg, 'max_calls=50')
        with contextlib.redirect_stdout(io.StringIO()): configure.apply_setting(cfg, 'max_calls=1')
        self.assertEqual(app.max_calls({'max_calls': 'x'}), app.MAX_CALLS)

    def test_a_full_queue_means_lines_busy(self):
        self.fill_lines()
        for n in range(app.call_queue.MAX_WAITING):
            self.sid = 'CA' + 'd' * 31 + str(n)
            self.assertIn('Enqueue', self.post('/voice').text)
        self.sid = 'CA' + 'e' * 32
        self.assertIn('all our lines are busy', self.post('/voice').text)

    def test_a_call_that_never_connects_frees_its_line(self):
        # 3 Dec: a caller hung up while the call was being set up; the relay never connected and the line stayed
        # taken for about 17 minutes, so the next callers waited in the queue.
        self.fill_lines()
        stuck = app.sessions['CA' + '0' * 32]
        stuck['started'] -= app.CONNECT_SECONDS + 1
        connected = app.sessions['CA' + '1' * 32]
        connected['started'] -= app.CONNECT_SECONDS + 1; connected['connected'] = True  # a long call: kept
        app.tidy_sessions()
        self.assertNotIn('CA' + '0' * 32, app.sessions); self.assertIn('CA' + '1' * 32, app.sessions)
        self.assertEqual(app.lines_in_use(), 5)
        self.sid = 'CA' + 'f' * 32
        self.assertIn('ConversationRelay', self.post('/voice').text)  # the freed line is used straight away

    def test_a_closed_relay_frees_its_line_even_without_end(self):
        self.fill_lines()
        self.assertEqual(app.lines_in_use(), 6)
        app.sessions['CA' + '0' * 32]['relay_closed'] = app.time.monotonic() - app.CLOSED_SECONDS - 1
        self.assertEqual(app.lines_in_use(), 5)
        app.tidy_sessions()
        self.assertEqual(len(app.sessions), 5)

    def test_unsigned_websocket_and_wrong_nonce_rejected(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect('/relay'):pass
        self.begin()
        with self.assertRaises(WebSocketDisconnect):
            with self.ws() as ws:
                self.setup(ws,'wrong');ws.receive_json()

    def test_sources_exclude_staff_contacts_and_validate_hashes(self):
        content=app.knowledge()
        self.assertIn('KB-TERMINAL-LSPC15MF',content)
        self.assertIn('KB-PURCHASE',content)
        self.assertNotIn('KB-STAFF-CONTACTS',content)
        self.assertNotIn('support@lsp.io',content)

    @unittest.skipUnless(app.inventory.path.is_file(),
                         'real inventory not present at '+str(app.inventory.path))
    def test_read_only_inventory_tool_and_stream(self):
        call=SimpleNamespace(type='function_call',name='lookup_device',call_id='tool-1',
            arguments=json.dumps({'hospital':'RNS','bed_id':'5EC0101','device_id':''}))
        fake=FakeClient([FakeStream(calls=[call]),FakeStream('The device was found; payment status is unknown.')])
        nonce=self.begin()
        with patch.object(conversation,'AsyncOpenAI',return_value=fake):
            with self.ws() as ws:
                self.setup(ws,nonce)
                ws.send_json({'type':'prompt','last':True,'voicePrompt':'Royal North Shore, bed 5EC0101.'})
                tokens=[]
                while True:
                    message=ws.receive_json();self.assertEqual(message['type'],'text')
                    if message['last']:break
                    tokens.append(message['token'])
                # A silent lookup first gets a holding acknowledgement, then the answer.
                self.assertEqual(''.join(tokens),'Got it. The device was found; payment status is unknown.')
        output=fake.requests[1]['input'][-1]
        result=json.loads(output['output'])
        self.assertTrue(result['device_found']);self.assertFalse(result['account_state_known'])
        self.assertIsNone(result['balance_owing'])
        self.assertEqual({t['name'] for t in fake.requests[0]['tools']},{'lookup_device', 'finish_call', 'get_guide', 'report_problem', 'start_flow', 'flow_record', 'flow_confirm', 'flow_cancel'})
        self.assertFalse(fake.requests[0]['store'])

    def test_clinical_end_callback_is_fixed_and_ends_call(self):
        call=SimpleNamespace(type='function_call',name='finish_call',call_id='end-1',
                             arguments='{"reason":"clinical"}')
        nonce=self.begin()
        with patch.object(conversation,'AsyncOpenAI',return_value=FakeClient([FakeStream(calls=[call])])):
            with self.ws() as ws:
                self.setup(ws,nonce)
                ws.send_json({'type':'prompt','last':True,'voicePrompt':'I need a nurse.'})
                # 15 Dec 2026: the closing words in the agent's own voice, not Twilio's <Say> voice.
                self.assertIn('nurse call button',self.closing(ws))
        end=fromstring(self.post('/end').text)
        self.assertIsNone(end.find('Say'));self.assertIsNotNone(end.find('Hangup'))

    def test_a_caller_who_hangs_up_is_not_recorded_as_goodbye(self):
        # Call review, 8 Dec 2026: calls 8108 and 7174 were hung up by the caller but listed as "goodbye".
        nonce=self.begin()
        with patch.object(conversation,'AsyncOpenAI',return_value=FakeClient([])):
            with self.ws() as ws:
                self.setup(ws,nonce)
        state=app.sessions[self.sid]
        for _ in range(50):
            if 'relay_closed' in state:break
            time.sleep(0.02)
        self.assertIsNone(state['reason'])  # shown as "hung up" on the dashboard
        # Test call 5912, 9 Dec: --find said "hang-up" and --list "?"; all three now say "hung up".
        self.assertIn('call ended (hung up)', app.transcripts.format_event({'kind': 'closed', 'reason': None}))
        call=SimpleNamespace(type='function_call',name='finish_call',call_id='end-1',arguments='{"reason":"goodbye"}')
        self.sid='CA'+'3'*32;nonce=self.begin()
        with patch.object(conversation,'AsyncOpenAI',return_value=FakeClient([FakeStream(calls=[call])])):
            with self.ws() as ws:
                self.setup(ws,nonce)
                ws.send_json({'type':'prompt','last':True,'voicePrompt':'That is all, bye.'})
                self.assertIn('Goodbye',self.closing(ws))
        self.assertEqual(app.sessions[self.sid]['reason'],'goodbye')

    def test_production_takes_its_public_address_from_env(self):
        # 10 Dec 2026: production's address is engineering's, set once as VOICE_PUBLIC_URL in .env; it was also
        # saved separately in the private config, and the two could differ (every call refused).
        path=self.private/'lspvoice.json'
        configure.save_config({**CFG,'public_base':'https://staging.example.invalid'},path)
        self.patch.stop()  # the real app.config(), reading the file
        try:
            with patch.object(app,'CONFIG',path):
                with patch.dict('os.environ',{'VOICE_PUBLIC_URL':''}):
                    self.assertEqual(app.config()['public_base'],'https://staging.example.invalid')  # staging, a PC
                with patch.dict('os.environ',{'VOICE_PUBLIC_URL':'https://voice.example.invalid/'}):
                    cfg=app.config()
                    self.assertEqual(cfg['public_base'],'https://voice.example.invalid')
                    data={'AccountSid':CFG['account_sid'],'CallSid':self.sid}
                    sig=RequestValidator(CFG['auth_token']).compute_signature('https://voice.example.invalid/voice',data)
                    response=self.client.post('/voice',data=data,headers={'X-Twilio-Signature':sig})
                    self.assertEqual(response.status_code,200)  # Twilio's signature for the .env address is accepted
                    relay=fromstring(response.text).find('Connect/ConversationRelay')
                    self.assertEqual(relay.attrib['url'],'wss://voice.example.invalid/relay')  # and the audio goes there
                with patch.dict('os.environ',{'VOICE_PUBLIC_URL':'https://voice.example.invalid/voice'}):
                    with self.assertRaises(ValueError):app.config()  # a path in it is refused, not used
        finally:
            self.patch.start()

    def test_configure_uses_the_env_address_and_wont_save_another(self):
        path=self.private/'lspvoice.json'
        configure.save_config({**CFG,'public_base':'https://staging.example.invalid'},path)
        with patch.object(configure,'CONFIG',path),patch.dict('os.environ',{'VOICE_PUBLIC_URL':'https://voice.example.invalid'}):
            with patch('sys.argv',['configure.py','--public-url','https://other.example.invalid']):
                with self.assertRaises(ValueError) as caught:configure.main()
            self.assertIn('VOICE_PUBLIC_URL',str(caught.exception))
            moved=[]
            with patch('sys.argv',['configure.py','--update-number']),\
                    patch.object(configure,'point_number',lambda config,force=False:moved.append(config['public_base'])),\
                    contextlib.redirect_stdout(io.StringIO()):
                configure.main()
            self.assertEqual(moved,['https://voice.example.invalid'])  # the number goes to the .env address
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['public_base'],'https://voice.example.invalid')

    # ---- Transfer to the support line (CEO, 13 Dec 2026) --------------------------------------------------------
    TRANSFER_CFG={**CFG,'transfer':'on','transfer_number':'+61755501234','transfer_hours':'always'}

    def test_support_hours_are_brisbane_time_and_said_in_sydney_time(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        bne=ZoneInfo('Australia/Brisbane')
        monday=lambda h,m:datetime(2026,12,14,h,m,tzinfo=bne)
        self.assertFalse(app.transfer.support_open(monday(8,29))); self.assertTrue(app.transfer.support_open(monday(8,30)))
        self.assertTrue(app.transfer.support_open(monday(16,59))); self.assertFalse(app.transfer.support_open(monday(17,0)))
        self.assertFalse(app.transfer.support_open(datetime(2026,12,12,10,0,tzinfo=bne)))  # a Saturday
        self.assertTrue(app.transfer.support_open(datetime(2026,12,13,23,30,tzinfo=ZoneInfo('UTC'))))  # 9:30 Monday in Brisbane
        self.assertEqual(app.transfer.hours_for_callers(monday(10,0)),'9:30 am to 6 pm')  # NSW daylight saving
        self.assertEqual(app.transfer.hours_for_callers(datetime(2026,7,13,10,0,tzinfo=bne)),'8:30 am to 5 pm')

    def test_transfer_settings(self):
        cfg={}
        configure.apply_setting(cfg,'transfer_number=07 5550 1234')
        self.assertEqual(cfg['transfer_number'],'+61755501234')
        for bad in ('transfer_number=12345','transfer_number=+44 20 7946 0000','transfer_ring_seconds=5','transfer_hours=sometimes'):
            with self.assertRaises(ValueError):configure.apply_setting(cfg,bad)
        self.assertFalse(app.transfer.available({**self.TRANSFER_CFG,'transfer':'off'}))
        self.assertFalse(app.transfer.available({**self.TRANSFER_CFG,'transfer_number':''}))
        self.assertTrue(app.transfer.available(self.TRANSFER_CFG))

    def test_the_agent_offers_a_transfer_only_when_one_is_possible(self):
        names=lambda cfg,now:{t['name'] for t in app.tool_specs(cfg,now)}
        cfg={**self.TRANSFER_CFG,'provider':'anthropic'}
        now=app.system_prompt(cfg,True)
        self.assertIn('explicitly asks to speak to a person',now); self.assertIn('transfer_to_support',names(cfg,True))
        self.assertIn('confused, unhappy or repeating themselves',now)  # confusion alone is not a request
        closed=app.system_prompt({**cfg,'transfer_hours':'business'},False)
        self.assertIn("you can't put them through now",closed); self.assertIn('Monday to Friday',closed)
        self.assertIn('callback request',closed); self.assertNotIn('transfer_to_support',names(cfg,False))
        off=app.system_prompt({**cfg,'transfer':'off'},False)
        self.assertIn("You can't transfer calls to a person",off); self.assertIn('log a ticket',off)
        self.assertIn('suggest they call again later',app.system_prompt({**cfg,'transfer':'off','tickets':'off'},False))

    def test_a_transfer_rings_the_support_number_with_the_whisper(self):
        self.patch.stop();p=patch.object(app,'config',return_value=self.TRANSFER_CFG);p.start();self.addCleanup(p.stop)
        self.begin()
        app.sessions[self.sid].update(reason='transfer',transfer={'summary':'Royal North Shore, 5 East bed 6, screen is black'})
        twiml=fromstring(self.post('/end',{'From':'+61491570156','To':'+61200000000'}).text)
        self.assertIn('Putting you through',twiml.find('Say').text)
        dial=twiml.find('Dial')
        self.assertEqual((dial.get('timeout'),dial.get('action')),('30',CFG['public_base']+'/transfer/done'))
        self.assertIsNone(dial.get('callerId'))  # the caller's own number is shown (Twilio's default when forwarding)
        number=dial.find('Number')
        self.assertEqual((number.text,number.get('url')),('+61755501234',CFG['public_base']+'/transfer/whisper'))
        whisper=self.post('/transfer/whisper',{'ParentCallSid':self.sid,'CallSid':'CA'+'9'*32}).text
        self.assertIn('LSPvoice transfer. Royal North Shore, 5 East bed 6, screen is black.',whisper)
        self.assertIn('Call reference',whisper)
        with patch.object(app.transfer,'number',return_value='+61200000000'):  # the number the caller rang: never dialled
            self.sid='CA'+'4'*32;self.begin();app.sessions[self.sid]['reason']='transfer'
            self.assertIsNone(fromstring(self.post('/end',{'To':'+61200000000'}).text).find('Dial'))

    def test_shown_number_and_whisper_settings(self):
        cfg={**self.TRANSFER_CFG,'transfer_caller_id':'ours','transfer_whisper':'off','transfer_ring_seconds':'20'}
        dial=fromstring(app.transfer.dial_twiml(cfg,'https://x.invalid','Hi','+61491570156','+61200000000',app.SAY_VOICE,app.for_voice)).find('Dial')
        self.assertEqual((dial.get('callerId'),dial.get('timeout')),('+61200000000','20'))
        self.assertIsNone(dial.find('Number').get('url'))

    def test_an_unanswered_transfer_logs_a_callback_ticket_not_urgent(self):
        self.patch.stop();p=patch.object(app,'config',return_value=self.TRANSFER_CFG);p.start();self.addCleanup(p.stop)
        folder=self.private/'transcripts';folder.mkdir()
        call=folder/f'20261214-100000-ref4721-{self.sid[-6:]}.jsonl';call.write_text('',encoding='utf-8')
        app.transfers[self.sid]={'summary':'Screen is black','reference':'4721','hospital':'Royal North Shore Hospital','expires':1e12}
        with patch.object(app.transcripts,'FOLDER',folder),patch.object(app.tickets,'DRY_RUN_LOG',self.private/'dry.jsonl'),\
                contextlib.redirect_stderr(io.StringIO()):
            said=self.post('/transfer/done',{'DialCallStatus':'no-answer','From':'+61491570156'}).text
            self.assertIn('nobody from the support team is free',said); self.assertIn('call you back on this number',said)
            logged=json.loads((self.private/'dry.jsonl').read_text(encoding='utf-8'))['body']
            self.assertNotIn('priority',logged)  # not urgent (project lead, 14 Dec)
            self.assertIn('Screen is black',logged['description']); self.assertIn('4721',logged['description'])
            self.assertEqual(logged['phone'],'+61491570156')
            note=json.loads(call.read_text(encoding='utf-8').splitlines()[-1])
            self.assertEqual((note['kind'],note['outcome']),('transfer','no-answer'))
            self.assertEqual(app.transcripts.summary(call)['ended'],'transfer not answered')
            app.transfers[self.sid]={'summary':'','reference':None,'hospital':'','expires':1e12}
            answered=self.post('/transfer/done',{'DialCallStatus':'completed','DialCallDuration':'95'})
            self.assertIsNotNone(fromstring(answered.text).find('Hangup'))
            self.assertEqual(app.transcripts.summary(call)['ended'],'transferred')

    def test_the_agent_ends_its_part_when_it_transfers(self):
        self.patch.stop();p=patch.object(app,'config',return_value=self.TRANSFER_CFG);p.start();self.addCleanup(p.stop)
        call=SimpleNamespace(type='function_call',name='transfer_to_support',call_id='t-1',
                             arguments='{"summary":"5 East bed 6, wants a person"}')
        nonce=self.begin()
        with patch.object(conversation,'AsyncOpenAI',return_value=FakeClient([FakeStream(calls=[call])])):
            with self.ws() as ws:
                self.setup(ws,nonce)
                ws.send_json({'type':'prompt','last':True,'voicePrompt':'Yes please, put me through.'})
                self.assertIn('Putting you through',self.closing(ws))
        self.assertEqual(app.sessions[self.sid]['reason'],'transfer')
        self.assertEqual(app.sessions[self.sid]['transfer'],{'summary':'5 East bed 6, wants a person'})
        twiml=fromstring(self.post('/end',{'From':'+61491570156'}).text)
        self.assertIsNone(twiml.find('Say'));self.assertIsNotNone(twiml.find('Dial'))  # said already: only the dialling

    def test_url_rejects_credentials_and_paths(self):
        for url in ['http://host','https://user:secret@host','https://host/voice','https://host?key=x']:
            with self.assertRaises(ValueError):validate_url(url)
        self.assertEqual(validate_url('https://pilot.example.invalid/'),'https://pilot.example.invalid')

    def test_interruption_cancels_unheard_generation_and_repairs_history(self):
        class BlockingStream(FakeStream):
            async def events(self):
                yield SimpleNamespace(type='response.output_text.delta',delta='Hello, this part was not heard.')
                await asyncio.Event().wait()
        fake=FakeClient([BlockingStream(),FakeStream('What would you like to check?')])
        nonce=self.begin()
        with patch.object(conversation,'AsyncOpenAI',return_value=fake):
            with self.ws() as ws:
                self.setup(ws,nonce)
                ws.send_json({'type':'prompt','last':True,'voicePrompt':'Hello.'})
                # the round has not ended, so none of its text has been sent to the caller
                ws.send_json({'type':'interrupt','utteranceUntilInterrupt':''})
                ws.send_json({'type':'prompt','last':True,'voicePrompt':'Wait, another question.'})
                said=[ws.receive_json()]
                while not said[-1]['last']:said.append(ws.receive_json())
        self.assertNotIn('not heard',''.join(m['token'] for m in said))
        self.assertEqual([x for x in fake.requests[1]['input'] if x.get('role')=='assistant'],[])

    def test_setup_stores_secrets_privately_without_printing(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'config.json'
            with patch.object(configure,'CONFIG',path),patch('sys.argv',['configure.py']),\
                 patch.object(configure,'getpass',side_effect=['AC'+'1'*32,'private-token','private-key']),\
                 patch('builtins.input',return_value=''),contextlib.redirect_stdout(io.StringIO()) as out:
                configure.main()
            self.assertTrue(is_private(path))
            self.assertNotIn('private-token',out.getvalue());self.assertNotIn('private-key',out.getvalue())
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['model'],'gpt-6.1-terra')


if __name__=='__main__':unittest.main()
