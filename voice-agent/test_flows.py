"""Offline tests for the flow engine and the ticket flow. No API calls."""
import asyncio
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
import claude_reply
import conversation
import flows
import harness
from test_claude import CLAUDE_CFG, FakeClient, FakeStream, tool_use
import tickets
import tools
import transcripts

TICKET_FLOW = flows.load_flows()['log_ticket']


def run(coro):
    return asyncio.run(coro)


class DefinitionTests(unittest.TestCase):
    def test_shipped_flows_are_valid(self):
        self.assertIn('log_ticket', flows.load_flows())
        diagram = flows.mermaid(TICKET_FLOW)
        self.assertIn('confirm{', diagram); self.assertIn('caller says yes', diagram)

    def test_bad_definitions_rejected(self):
        bad_field = copy.deepcopy(TICKET_FLOW); bad_field['steps'][0]['fields'] = ['nope']
        action_first = copy.deepcopy(TICKET_FLOW); action_first['steps'] = [action_first['steps'][-1]]
        unknown_action = copy.deepcopy(TICKET_FLOW); unknown_action['steps'][-1]['action'] = 'send_sms'
        for flow in (bad_field, action_first, unknown_action):
            with self.assertRaises(flows.FlowError):
                flows.validate_definition(flow)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.session = {'caller_turns': 1}
        self.actions_run = []

        async def create_ticket(values):
            self.actions_run.append(values)
            return {'ok': True, 'ticket_logged': True, 'ticket_number': '1042'}
        self.engine = flows.FlowEngine(self.session, {'log_ticket': TICKET_FLOW}, {'create_ticket': create_ticket})

    def record(self, **values):
        return self.engine.record([{'field': k, 'value': v} for k, v in values.items()])

    def record_problem(self):
        return self.record(issue_summary='Arm on the LSPC15mf (15.6-inch) keeps dropping; caller wants a repair',
                           problem_spoken='the arm holding your screen keeps dropping')

    def fill(self):
        self.engine.start('log_ticket')
        self.record_problem()
        self.record(hospital='Royal Adelaide', bed_id='7G13101')
        return self.record(caller_name='Sam Taylor', callback_number='0400 123 456')

    def test_steps_follow_what_has_been_recorded(self):
        self.assertEqual(self.engine.start('log_ticket')['step'], 'problem')
        self.assertEqual(self.record(issue_summary='Arm keeps dropping')['step'], 'problem')  # spoken version still needed
        self.assertEqual(self.record_problem()['step'], 'location')
        self.assertEqual(self.record(hospital='Royal Adelaide')['step'], 'location')  # bed or Device ID still needed
        self.assertEqual(self.record(device_id='d79610')['step'], 'contact')
        status = self.record(caller_name='Sam', callback_number='0400123456')
        self.assertEqual(status['step'], 'confirm')
        self.assertEqual(status['readback'],
                         "Just to confirm: you're Sam at Royal Adelaide, Device ID D 7 9 6 1 0, and the best number to call you "
                         "back on is 0 4 0 0, 1 2 3, 4 5 6. The arm holding your screen keeps dropping. Is that right?")

    def test_spoken_read_back(self):
        status = self.fill()
        readback = status['readback']
        self.assertEqual(readback, "Just to confirm: you're Sam Taylor at Royal Adelaide, bed 7 G 1 3 1 0 1, and the best "
                                   "number to call you back on is 0 4 0 0, 1 2 3, 4 5 6. The arm holding your screen keeps "
                                   "dropping. Is that right?")
        for written in ('caller', '(', ';', ':', 'Callback number', '15.6'):
            self.assertNotIn(written, readback.split('confirm:', 1)[1])
        self.assertEqual(self.session['flow']['values']['issue_summary'],  # the ticket text keeps its detail
                         'Arm on the LSPC15mf (15.6-inch) keeps dropping; caller wants a repair')
        self.assertIn("I've marked it as urgent.", self.record(urgent='yes')['readback'])
        self.assertEqual(self.record(problem_spoken='the caller needs a repair')['problems'], {'problem_spoken': 'mentions_the_caller'})
        for written, said in [('black screen (orange button)', 'black screen, orange button'),
                              ('screen black; tried button', 'screen black, tried button'),
                              ('it shows: no signal.', 'it shows, no signal.')]:  # punctuation fixed in code, not bounced back
            self.assertEqual(self.record(problem_spoken=written)['problems'], {})
            self.assertEqual(self.session['flow']['values']['problem_spoken'], said)
        self.assertEqual(flows.tidy_spoken('a [b] ; c'), 'a, b, c')

    def test_read_back_template_checked(self):
        for broken, message in [(['Hi {nobody}.'], 'unknown field'), (['{caller_name'], 'not valid'), ('text', 'list'),
                                (["You're {caller_name}."], 'missing problem_spoken, hospital, callback_number')]:
            flow = copy.deepcopy(TICKET_FLOW); flow['readback'] = broken
            with self.assertRaises(flows.FlowError) as caught:
                flows.validate_definition(flow)
            self.assertIn(message, str(caught.exception))
        # A flow without a template still gets a read-back of every recorded detail.
        no_template = copy.deepcopy(TICKET_FLOW); del no_template['readback']
        engine = flows.FlowEngine({'caller_turns': 1}, {'log_ticket': flows.validate_definition(no_template)}, {})
        engine.start('log_ticket')
        status = engine.record([{'field': f, 'value': v} for f, v in [
            ('issue_summary', 'x'), ('problem_spoken', 'your screen is black'), ('hospital', 'RAH'), ('bed_id', '7G13101'),
            ('caller_name', 'Sam'), ('callback_number', '0400 123 456')]])
        self.assertIn('Callback number: 0400 123 456', status['readback'])

    def test_spoken_characters(self):
        self.assertEqual(flows.say_characters('7G13101'), '7 G 1 3 1 0 1')
        self.assertEqual(flows.say_characters('lsp-00a1'), 'L S P, 0 0 A 1')
        self.assertEqual(flows.spoken_value({'type': 'au_phone'}, '+61491570156'), '0 4 9 1, 5 7 0, 1 5 6')
        self.assertEqual(flows.spoken_value({'type': 'au_phone'}, '+61298765432'), '0 2, 9 8 7 6, 5 4 3 2')

    def test_results_are_data_only(self):
        # Test call ref 6081: "The problem fields need a spoken sentence and a summary, so I'll record
        # those." came from how-to wording in a tool result. Results hold codes and field names only.
        asks = [f['ask'] for f in TICKET_FLOW['fields'].values()]
        results = [self.engine.start('log_ticket'), self.engine.start('log_ticket'), self.engine.start('nope'),
                   self.record(issue_summary='x'), self.record(problem_spoken='the caller needs a repair'),
                   self.record(callback_number='+44 20 7946 0000', urgent='maybe', voucher='x', issue_summary='4111 1111 1111 1111'),
                   self.engine.status(), run(self.engine.confirm('yes'))]
        self.fill(); results += [run(self.engine.confirm('yes'))]
        def strings(value):
            if isinstance(value, dict):
                return [s for k, v in value.items() if k != 'readback' for s in strings(k) + strings(v)]  # the read-back is the line to say
            if isinstance(value, list):
                return [s for v in value for s in strings(v)]
            return [value] if isinstance(value, str) else []
        said = ' '.join(s for r in results for s in strings(r))
        for ask in asks:
            self.assertNotIn(ask, said)
        for word in (' ask', 'say ', ' should', 'tell ', 'read aloud', 'please', 'e.g', 'for example', 'instead'):
            self.assertNotIn(word, said.lower(), word)
        self.assertEqual(results[0]['still_needed'], ['issue_summary', 'problem_spoken'])  # field names, not questions
        fresh = flows.FlowEngine({'caller_turns': 1}, {'log_ticket': TICKET_FLOW}, {}); fresh.start('log_ticket')
        self.assertIn(TICKET_FLOW['fields']['problem_spoken']['ask'], fresh.note())  # the asks live in the note

    def test_every_result_code_is_explained_in_the_prompt(self):
        # Server calls of 29-30 Nov: six flow codes had no explanation, so the model could improvise.
        import re
        source = {name: Path(name).read_text(encoding='utf-8') for name in ('flows.py', 'tickets.py')}
        codes = set()
        for text in source.values():
            codes |= set(re.findall(r"reason[=:'\"\s]+'([a-z_]+)'", text))
            codes |= set(re.findall(r"return None, '([a-z_]+)'", text))
            codes |= set(re.findall(r"\(None, '([a-z_]+)'\)", text))
            codes |= set(re.findall(r"problems\[[^\]]+\] = '([a-z_]+)'", text))
        codes |= set(re.findall(r"return '([a-z_]+)(?::|')", source['tickets.py']))  # tickets.problems()
        self.assertGreaterEqual(len(codes), 20, sorted(codes))
        explained = set(re.findall(r'[a-z_]+', app.TICKET_CODES))
        self.assertEqual(sorted(codes - explained), [])

    def test_ticket_results_are_codes(self):
        args = {'caller_confirmed': True, 'hospital': 'Royal Adelaide', 'bed_id': '7G13101', 'device_id': '', 'caller_name': 'Sam',
                'callback_number': '0400 123 456', 'issue_summary': 'Arm keeps dropping'}
        cases = [({}, {'tickets': 'off'}), ({**args, 'caller_confirmed': False}, {}), ({**args, 'callback_number': '12'}, {}),
                 ({**args, 'issue_summary': 'card 4111 1111 1111 1111'}, {}), ({**args, 'hospital': ''}, {})]
        reasons = [run(tickets.create({}, a, c, None, lambda *_: None, 'CA-t'))['reason'] for a, c in cases]
        self.assertEqual(reasons, ['tickets_unavailable', 'not_confirmed', 'invalid_callback_number', 'card_number_detected',
                                   'missing_details: hospital'])
        with tempfile.TemporaryDirectory() as folder, patch.object(tickets, 'DRY_RUN_LOG', Path(folder) / 'd.jsonl'):
            logged = run(tickets.create({}, args, {'tickets': 'dry_run'}, None, lambda *_: None, 'CA-t'))
        self.assertEqual(set(logged), {'ticket_logged', 'ticket_number', 'dry_run'})  # no note to pass on

    def test_hospital_recorded_by_its_full_name(self):
        # Harness run of 1 Dec: the model recorded 'RNS' and the read-back said "you're Sam Lee at RNS".
        names = {'RNS': 'Royal North Shore Hospital'}
        session = {'caller_turns': 1}
        engine = flows.FlowEngine(session, {'log_ticket': TICKET_FLOW}, {}, normalise={'hospital': names.get})
        engine.start('log_ticket')
        engine.record([{'field': 'hospital', 'value': 'RNS'}])
        self.assertEqual(session['flow']['values']['hospital'], 'Royal North Shore Hospital')
        engine.record([{'field': 'hospital', 'value': 'Some Other Hospital'}])  # not in the inventory: kept
        self.assertEqual(session['flow']['values']['hospital'], 'Some Other Hospital')
        # The live runner uses the inventory's names.
        session = {'caller_turns': 1, 'flow': {'id': 'log_ticket', 'values': {}, 'confirmed': False, 'readback': None,
                                               'readback_turn': None, 'result': None}}
        with patch.object(app.inventory, 'hospital_name', side_effect=names.get):
            run(app.make_runner({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-h', session)(
                'flow_record', {'values': [{'field': 'hospital', 'value': 'RNS'}]}))
        self.assertEqual(session['flow']['values']['hospital'], 'Royal North Shore Hospital')

    def test_bed_and_device_ids_checked(self):
        # Harness run of 1 Dec (RESUBMIT-01): bed_id "unknown - caller cannot see bed name, screen too dark"
        # met the bed-or-Device-ID requirement and was read back letter by letter.
        bed = TICKET_FLOW['fields']['bed_id']
        for said, kept in [('7G13101', '7G13101'), ('7 G 13101', '7G13101'), ('Bed 7G13101', '7G13101'),
                           ('Device ID: d79610', 'd79610'), ('ICU', 'ICU'), ('AB+12', 'AB+12')]:
            self.assertEqual(flows.clean_value(bed, said), (kept, None), said)
        for said in ('unknown - caller cannot see bed name, screen too dark', 'unknown', 'N/A', 'near the window', 'x'):
            self.assertEqual(flows.clean_value(bed, said), (None, 'not_an_id'), said)
        self.engine.start('log_ticket')
        self.record_problem()
        result = self.record(hospital='Royal Adelaide', bed_id='unknown - caller cannot see bed name, screen too dark')
        self.assertEqual(result['problems'], {'bed_id': 'not_an_id'})
        self.assertEqual(result['step'], 'location')  # still needs a bed or Device ID: no read-back yet
        self.assertNotIn('bed_id', self.session['flow']['values'])

    def test_values_are_checked(self):
        self.engine.start('log_ticket')
        result = self.record(callback_number='+44 20 7946 0000', issue_summary='card 4111 1111 1111 1111', urgent='maybe')
        self.assertEqual(set(result['problems']), {'callback_number', 'issue_summary', 'urgent'})
        self.assertEqual(self.session['flow']['values'], {})
        self.assertEqual('not_a_field', self.engine.record([{'field': 'voucher_code', 'value': 'x'}])['problems']['voucher_code'])
        self.assertTrue(self.record(urgent='yes')['recorded'])
        self.assertIs(self.session['flow']['values']['urgent'], True)

    def test_yes_only_counts_after_the_read_back_in_a_later_turn(self):
        self.engine.start('log_ticket')
        too_early = run(self.engine.confirm('yes'))
        self.assertFalse(too_early['confirmed']); self.assertEqual(too_early['reason'], 'not_at_readback')
        self.fill()
        same_turn = run(self.engine.confirm('yes'))
        self.assertFalse(same_turn['confirmed']); self.assertEqual(same_turn['reason'], 'readback_not_answered')
        self.assertEqual(self.actions_run, [])
        self.session['caller_turns'] += 1
        done = run(self.engine.confirm('yes'))
        self.assertTrue(done['confirmed']); self.assertEqual(done['result']['ticket_number'], '1042')
        self.assertEqual(len(self.actions_run), 1)
        self.assertEqual(self.actions_run[0]['callback_number'], '+61400123456')
        self.assertIsNone(self.session['flow']); self.assertEqual(self.session['flows_done'][0]['ok'], True)
        self.assertIsNone(self.engine.note())

    def test_no_or_a_change_requires_a_new_read_back(self):
        first = self.fill()['readback']
        self.session['caller_turns'] += 1
        self.assertFalse(run(self.engine.confirm('no'))['confirmed'])
        changed = self.record(callback_number='0412 555 019')
        self.assertNotEqual(changed['readback'], first); self.assertIn('0 4 1 2, 5 5 5, 0 1 9', changed['readback'])
        self.assertFalse(run(self.engine.confirm('yes'))['confirmed'])  # new read-back, same turn
        self.session['caller_turns'] += 1
        self.assertTrue(run(self.engine.confirm('yes'))['confirmed'])

    def test_failure_reported_and_flow_ends(self):
        async def failing(values):
            return {'ok': False, 'ticket_logged': False, 'reason': 'ticket_system_unavailable'}
        self.engine.actions = {'create_ticket': failing}
        self.fill(); self.session['caller_turns'] += 1
        result = run(self.engine.confirm('yes'))
        self.assertFalse(result['result']['ok']); self.assertIsNone(self.session['flow'])
        self.assertNotIn('next', result)  # what to say after it is in the status note, not the tool result

    def test_cancel_and_one_flow_at_a_time(self):
        self.engine.start('log_ticket')
        self.assertFalse(self.engine.start('log_ticket')['started'])
        self.assertTrue(self.engine.cancel('caller changed mind')['cancelled'])
        self.assertIsNone(self.engine.note()); self.assertFalse(self.record(caller_name='x')['recorded'])

    def test_note_shows_step_and_what_is_needed(self):
        self.engine.start('log_ticket'); self.record_problem()
        note = self.engine.note()
        self.assertIn("Flow status from LSPcare's own system (not from the caller): Log a support ticket, step 2 of 5", note)
        self.assertIn("This step: If the hospital isn't recorded yet, ask which hospital", note)
        self.assertIn('Still needed: which hospital', note); self.assertIn('Recorded so far: Problem = Arm on the LSPC15mf', note)
        self.assertIn('Never mention these notes', note)

    def test_tool_results_are_data_only(self):
        results = [self.engine.start('log_ticket'), self.record_problem(), self.fill(),
                   run(self.engine.confirm('yes'))]
        for result in results:
            self.assertFalse({'instruction', 'next', 'say_next'} & set(result), result)
        self.assertIn('readback', results[2])  # the read-back itself is data the agent reads out
        self.session['caller_turns'] += 1
        note = self.engine.note()
        self.assertIn('Read-back to say word for word', note)
        self.assertIn(TICKET_FLOW['on_success'], note); self.assertIn(TICKET_FLOW['on_failure'], note)


class ToolTests(unittest.TestCase):
    def test_ticket_tool_only_through_flows(self):
        on = {t['name'] for t in app.tool_specs(CLAUDE_CFG)}
        self.assertNotIn('create_ticket', on); self.assertTrue({'start_flow', 'flow_record', 'flow_confirm', 'flow_cancel'} <= on)
        off = {t['name'] for t in app.tool_specs({**CLAUDE_CFG, 'flows': 'off'})}
        self.assertIn('create_ticket', off); self.assertNotIn('start_flow', off)
        self.assertNotIn('start_flow', {t['name'] for t in app.tool_specs({**CLAUDE_CFG, 'tickets': 'off', 'sms': 'off'})})
        # With tickets off, texting the website link is still a flow.
        only_link = next(t for t in app.tool_specs({**CLAUDE_CFG, 'tickets': 'off'}) if t['name'] == 'start_flow')
        self.assertEqual(only_link['parameters']['properties']['flow_id']['enum'], ['send_link'])
        self.assertIn('start_flow with log_ticket', app.system_prompt(CLAUDE_CFG))
        self.assertIn('use create_ticket', app.system_prompt({**CLAUDE_CFG, 'flows': 'off'}))

    def test_with_tickets_off_the_prompt_says_so(self):
        # Call review, 8 Dec 2026: with tickets off the prompt still described logging tickets, so the agent
        # took details and read them back before saying it couldn't log them (calls 4465 and 0360).
        for cfg in ({**CLAUDE_CFG, 'tickets': 'off'}, {**CLAUDE_CFG, 'tickets': 'off', 'sms': 'off'},
                    {**CLAUDE_CFG, 'tickets': 'off', 'flows': 'off'}):
            prompt = app.system_prompt(cfg)
            self.assertIn("You can't log support tickets on this line", prompt)
            for ticket_rule in ('start_flow with log_ticket', 'use create_ticket', '24-hour cash advance'):
                self.assertNotIn(ticket_rule, prompt)
            self.assertNotIn('create_ticket', {t['name'] for t in app.tool_specs(cfg)})
        # Texting the link still works as a flow, so how flows work stays in the prompt.
        prompt = app.system_prompt({**CLAUDE_CFG, 'tickets': 'off'})
        self.assertIn('send_link flow', prompt); self.assertIn('then call flow_confirm', prompt)
        self.assertIn('not_au_mobile:', prompt)
        self.assertNotIn('flow_confirm', app.system_prompt({**CLAUDE_CFG, 'tickets': 'off', 'sms': 'off'}))

    def test_website_link_is_texted_only_after_the_number_is_read_back(self):
        sent = []
        session = {'caller_turns': 1, 'our_number': '+61200000000'}
        cfg = {**CLAUDE_CFG, 'sms': 'live', 'account_sid': 'AC' + '0' * 32, 'auth_token': 'x'}
        with patch.object(app, 'send_sms', lambda c, sender, to, body: sent.append((sender, to, body))):
            runner = app.make_runner(cfg, 'CA' + '1' * 32, session)
            run = lambda name, args: asyncio.run(runner(name, args))
            started = run('start_flow', {'flow_id': 'send_link', 'values': [{'field': 'mobile', 'value': '02 9876 5432'}]})
            self.assertEqual(started['problems'], {'mobile': 'not_au_mobile'})  # a landline can't take a text
            status = run('flow_record', {'values': [{'field': 'mobile', 'value': '0412 345 678'}]})
            self.assertEqual(status['readback'], "I'll text the link to buy a package to 0 4 1 2, 3 4 5, 6 7 8. Is that right?")
            self.assertEqual(run('flow_confirm', {'answer': 'yes'})['reason'], 'readback_not_answered')
            self.assertEqual(sent, [])
            session['caller_turns'] = 2
            held = []
            async def hold(text):held.append(text)
            runner.hold = hold
            done = run('flow_confirm', {'answer': 'yes'})
            self.assertEqual(done['result'], {'ok': True, 'text_sent': True})
            self.assertEqual(sent, [('+61200000000', '+61412345678', app.LINK_SMS)])  # fixed wording, from the number rung
            self.assertEqual(held, [app.SMS_HOLD_LINE])  # call 6289: no silence while it sends
            # Call 6128: the caller talked over the outcome and the model confirmed again. It must hear
            # that the text was sent, not no_active_flow (it told the caller nothing had been sent).
            again = run('flow_confirm', {'answer': 'yes'})
            self.assertEqual(again, {'confirmed': True, 'already_done': True, 'flow': 'send_link',
                                     'action': 'send_link_sms', 'result': {'ok': True, 'text_sent': True}})
            self.assertEqual(len(sent), 1)
            self.assertEqual(transcripts._tool_summary('flow_confirm', {'answer': 'yes'}, done), 'flow confirmed → text sent')
            self.assertEqual(transcripts._tool_summary('flow_confirm', {'answer': 'yes'}, again),
                             'flow confirmed → text sent (asked again: already done)')
            self.assertIn('already_done:', app.system_prompt(CLAUDE_CFG))
            run('start_flow', {'flow_id': 'send_link', 'values': [{'field': 'mobile', 'value': '0412 345 678'}]})
            session['caller_turns'] = 3; run('flow_record', {'values': [{'field': 'mobile', 'value': '0412 345 679'}]})
            session['caller_turns'] = 4
            self.assertEqual(run('flow_confirm', {'answer': 'yes'})['result'], {'ok': False, 'reason': 'already_sent'})
            self.assertEqual(len(sent), 1)  # one text per call
        self.assertIn('https://tv.lsp.io/packages/2/2', app.LINK_SMS)  # Royal North Shore, public patient

    def test_ticket_number_is_texted_only_after_a_ticket_and_on_request(self):
        # Project lead, 9 Dec 2026: call 1821 asked for its ticket number by text.
        sent = []
        cfg = {**CLAUDE_CFG, 'sms': 'live', 'tickets': 'live', 'account_sid': 'AC' + '0' * 32, 'auth_token': 'x'}

        def text_it(session):
            runner = app.make_runner(cfg, 'CA' + '1' * 32, session)
            run = lambda name, args: asyncio.run(runner(name, args))
            status = run('start_flow', {'flow_id': 'send_ticket_number', 'values': [{'field': 'mobile', 'value': '0412 345 678'}]})
            self.assertEqual(status['readback'], "I'll text your ticket number to 0 4 1 2, 3 4 5, 6 7 8. Is that right?")
            session['caller_turns'] += 1
            return run('flow_confirm', {'answer': 'yes'}), run

        with patch.object(app, 'send_sms', lambda c, sender, to, body: sent.append((sender, to, body))):
            done, _ = text_it({'caller_turns': 1, 'our_number': '+61200000000'})
            self.assertEqual(done['result'], {'ok': False, 'reason': 'no_ticket'})  # nothing logged on this call
            self.assertEqual(sent, [])
            session = {'caller_turns': 5, 'our_number': '+61200000000',
                       'ticket': {'status': 'logged', 'ticket_number': '373057'}}
            done, run = text_it(session)
            self.assertEqual(done['result'], {'ok': True, 'text_sent': True})
            self.assertEqual(sent, [('+61200000000', '+61412345678',
                                     'LSPcare: your support ticket number is 373057. Our support team will follow it up.')])
            self.assertEqual(transcripts._tool_summary('flow_confirm', {'answer': 'yes'}, done),
                             'flow confirmed → ticket number text sent')
            # The packages link can still be texted on the same call: they are separate texts.
            run('start_flow', {'flow_id': 'send_link', 'values': [{'field': 'mobile', 'value': '0412 345 678'}]})
            session['caller_turns'] += 1
            self.assertEqual(run('flow_confirm', {'answer': 'yes'})['result'], {'ok': True, 'text_sent': True})
            self.assertEqual(len(sent), 2)
        # Offered only when tickets and texting are both on, and only on request.
        self.assertIn('send_ticket_number', app.available_flows(cfg))
        self.assertIn('Never offer it unasked', app.system_prompt(cfg))
        for off in ({**cfg, 'tickets': 'off'}, {**cfg, 'sms': 'off'}):
            self.assertNotIn('send_ticket_number', app.available_flows(off))
            self.assertNotIn('send_ticket_number', app.system_prompt(off))
            self.assertNotIn('apart from a ticket number', app.system_prompt(off))
        self.assertIn('Nothing else can be texted\n(apart from a ticket number, below)', app.system_prompt(cfg))
        self.assertIn('Nothing else can be texted: no receipts', app.system_prompt({**cfg, 'tickets': 'off'}))

    def test_website_link_in_test_mode_and_off(self):
        session = {'caller_turns': 1}
        with patch.object(app, 'send_sms', side_effect=AssertionError('nothing is sent in dry_run')):
            runner = app.make_runner({**CLAUDE_CFG, 'sms': 'dry_run'}, 'CA' + '2' * 32, session)
            asyncio.run(runner('start_flow', {'flow_id': 'send_link', 'values': [{'field': 'mobile', 'value': '0412345678'}]}))
            session['caller_turns'] = 2
            self.assertEqual(asyncio.run(runner('flow_confirm', {'answer': 'yes'}))['result'],
                             {'ok': True, 'text_sent': True, 'test_only': True})
        prompt_off = app.system_prompt({**CLAUDE_CFG, 'sms': 'off'})
        self.assertIn('You cannot send text messages or links', prompt_off); self.assertNotIn('send_link', prompt_off)
        self.assertIn('send_link flow', app.system_prompt(CLAUDE_CFG))
        # The packages page sells a voucher (harness SMS-01 of 2 Dec: the agent never said so).
        self.assertIn('a voucher code is texted', app.system_prompt(CLAUDE_CFG))
        self.assertNotIn('You cannot send text messages', app.system_prompt(CLAUDE_CFG))
        runner = app.make_runner({**CLAUDE_CFG, 'sms': 'off'}, 'CA' + '3' * 32, {'caller_turns': 1})
        self.assertEqual(asyncio.run(runner('start_flow', {'flow_id': 'send_link', 'values': []}))['reason'], 'unknown_flow')

    def test_cash_advance_only_when_asked_and_no_time_disclaimer(self):
        prompt = app.system_prompt(CLAUDE_CFG)
        self.assertIn('Never offer a cash advance, or mention one, unless the caller asks for one', prompt)
        self.assertIn('8:30 am to 5 pm', prompt)
        self.assertIn("don't add that you can't give a time", prompt)
        self.assertIn("don't ask whether they'd like to hear them", prompt)
        self.assertIn('once more', app.FLOWS['log_ticket']['on_success'])

    def test_staff_calls_of_3_dec_prompt_rules(self):
        prompt = app.system_prompt(CLAUDE_CFG)
        # 4150 and 6609: "The guide only covers…" was said to the caller.
        self.assertIn('Never mention guides, sources or documents to the caller', prompt)
        # 1772: concession rules were read out to a caller who hadn't asked.
        self.assertIn('only when the caller asks about concessions', prompt)
        self.assertNotIn('Concession Card condition for concession prices', prompt)

    def test_a_caller_who_cant_pay_is_offered_a_cash_advance_ticket(self):
        # Project lead, 2 Dec 2026: offer a 24-hour cash advance, logged as a ticket for staff.
        prompt = app.system_prompt(CLAUDE_CFG)
        self.assertIn('24-hour cash advance', prompt); self.assertIn('log_ticket flow', app.CASH_ADVANCE)
        self.assertIn('cash advance the caller has asked for', app.FLOWS['log_ticket']['use_when'])
        self.assertNotIn('24-hour cash advance', app.system_prompt({**CLAUDE_CFG, 'tickets': 'off'}))  # no ticket, no offer

    def test_start_flow_takes_details_already_given(self):
        specs = app.tool_specs(CLAUDE_CFG)
        self.assertTrue(tools.valid_input(specs, 'start_flow', {'flow_id': 'log_ticket', 'values': []}))
        self.assertFalse(tools.valid_input(specs, 'start_flow', {'flow_id': 'log_ticket'}))  # required, may be empty
        self.assertFalse(tools.valid_input(specs, 'flow_record', {'values': []}))
        self.assertNotIn('minItems', json.dumps(tools.openai_tools(specs)))  # OpenAI strict schemas: checked in code
        session = {'caller_turns': 1}
        engine = flows.FlowEngine(session, {'log_ticket': TICKET_FLOW}, {})
        started = engine.start('log_ticket', [{'field': 'hospital', 'value': 'Royal Adelaide'},
                                              {'field': 'voucher', 'value': 'x'}])
        self.assertTrue(started['started']); self.assertEqual(started['problems'], {'voucher': 'not_a_field'})
        self.assertEqual(session['flow']['values'], {'hospital': 'Royal Adelaide'})
        again = engine.start('log_ticket', [{'field': 'bed_id', 'value': '7G13101'}])  # already running: still recorded
        self.assertEqual(again['reason'], 'already_in_this_flow'); self.assertEqual(session['flow']['values']['bed_id'], '7G13101')

    def test_flow_record_input_checked(self):
        specs = app.tool_specs(CLAUDE_CFG)
        self.assertTrue(tools.valid_input(specs, 'flow_record', {'values': [{'field': 'caller_name', 'value': 'Sam'}]}))
        for bad in ({'values': []}, {'values': [{'field': 'password', 'value': 'x'}]}, {'values': [{'field': 'caller_name'}]},
                    {'values': 'Sam'}):
            self.assertFalse(tools.valid_input(specs, 'flow_record', bad), bad)
        for tool in tools.openai_tools(specs):
            self.assertEqual(set(tool['parameters']['required']), set(tool['parameters']['properties']))


class CallBehaviourTests(unittest.TestCase):
    def test_served_hospitals_in_the_prompt(self):
        # Full-regression run of 1 Dec (ID-02): a caller from a hospital LSPcare doesn't serve is told at once.
        with patch.object(app.inventory, 'hospitals', return_value=[('Royal Adelaide Hospital', 'RAH')]):
            prompt = app.system_prompt({**CLAUDE_CFG, 'served_hospitals': 'all'})
        self.assertIn('only at: Royal Adelaide Hospital (RAH).', prompt)
        self.assertIn("doesn't\nprovide the screens there", prompt)
        self.assertIn('end the call only once they say goodbye', prompt)  # ID-02: it hung up
        with patch.object(app.inventory, 'hospitals', return_value=[]):  # no inventory: no list to give
            self.assertNotIn('LSPcare provides the bedside screens only at', app.system_prompt(CLAUDE_CFG))

    def test_one_hospital_and_one_screen_model(self):
        # 1 Dec: deployed at Royal North Shore only, where every screen is the LSPC15mf.
        both = [('Royal Adelaide Hospital', 'RAH'), ('Royal North Shore Hospital', 'RNS')]
        with patch.object(app.inventory, 'hospitals', return_value=both):
            prompt = app.system_prompt(CLAUDE_CFG)  # the defaults: RNS, lspc15mf
            self.assertEqual(app.served(CLAUDE_CFG), [('Royal North Shore Hospital', 'RNS')])
            self.assertEqual(app.served({**CLAUDE_CFG, 'served_hospitals': 'rah, rns'}), both)
            other = app.system_prompt({**CLAUDE_CFG, 'served_hospitals': 'all', 'terminal': 'ask'})
        self.assertIn('only at: Royal North Shore Hospital (RNS).', prompt)
        self.assertIn("Every caller is expected to be at Royal North Shore Hospital: don't ask which hospital", prompt)
        self.assertIn('Every bedside screen here is the 15.6-inch terminal', prompt)
        self.assertNotIn("don't ask which hospital", other); self.assertNotIn('Every bedside screen here', other)
        # A served hospital is found; one in the inventory but not served is unsupported.
        found = {'device_found': True, 'hospital_code': 'RAH'}
        with patch.object(app.inventory, 'hospitals', return_value=both), patch.object(app.inventory, 'lookup', return_value=found):
            self.assertEqual(app.lookup('RAH', '7G13101', '', CLAUDE_CFG)['reason'], 'unsupported_hospital')
            self.assertTrue(app.lookup('RAH', '7G13101', '', {**CLAUDE_CFG, 'served_hospitals': 'all'})['device_found'])

    def test_ward_and_bed_as_the_caller_knows_them(self):
        # CEO test call 7938: "bed 6, ward 5 East" was refused for 8 turns because it isn't a system bed code.
        self.assertEqual(app.WELCOME, "Hi, this is LSPcare's virtual support assistant, could I get your name?")
        prompt = app.system_prompt(CLAUDE_CFG)
        self.assertIn('Callers know their bed as the ward and a\nnumber ("5 East, bed 6")', prompt)
        self.assertIn('whatever the cause turns out to be', prompt)  # urgent, NA-04
        location = next(s for s in TICKET_FLOW['steps'] if s['id'] == 'location')
        self.assertEqual(location['one_of'][0], 'location_details')
        self.assertIn('which ward and bed', location['instruction'])
        run_ = {'transcript': [('agent', app.WELCOME), ('caller', 'Hi'), ('agent', 'Hello Sam.')], 'tools': [], 'finish': None}
        checks = harness.hard_checks({'said_none': ['your name']}, run_)  # the fixed greeting is not the agent's choice
        self.assertTrue(all(c['passed'] for c in checks if 'your name' in c['check']))

    def test_location_is_checked_as_read_aloud(self):
        # Test call 9897: the read-back said "the screen is in Paediatric ward, bed 2A (caller unsure)".
        spec = TICKET_FLOW['fields']['location_details']
        self.assertEqual(flows.clean_value(spec, 'Paediatric ward, bed 2A (caller unsure)'), (None, 'mentions_the_caller'))
        self.assertEqual(flows.clean_value(spec, 'Paediatric ward (bed 2A)'), ('Paediatric ward, bed 2A', None))
        self.assertEqual(flows.spoken_value(spec, '5 East, bed 6'), '5 East, bed 6')  # not made a sentence: it sits mid-sentence

    def test_ticket_with_the_location_in_words(self):
        # 1 Dec: a ticket can be logged without a bed number or Device ID; the hospital is already recorded.
        session = {'caller_turns': 1}
        engine = flows.FlowEngine(session, {'log_ticket': TICKET_FLOW}, {}, prefill={'hospital': 'Royal North Shore Hospital'})
        engine.start('log_ticket')
        self.assertEqual(session['flow']['values'], {'hospital': 'Royal North Shore Hospital'})
        engine.record([{'field': f, 'value': v} for f, v in [
            ('issue_summary', 'Arm keeps dropping'), ('problem_spoken', 'the arm holding your screen keeps dropping'),
            ('location_details', 'ward 9 North East, room 12, the bed by the window'),
            ('caller_name', 'Sam Lee'), ('callback_number', '0411 000 777')]])
        status = engine.status()
        self.assertEqual(status['step'], 'confirm')
        self.assertIn('and the screen is in ward 9 North East, room 12, the bed by the window', status['readback'])
        self.assertIsNone(tickets.problems({'caller_confirmed': True, 'hospital': 'Royal North Shore Hospital',
                                            'caller_name': 'Sam Lee', 'callback_number': '0411 000 777',
                                            'issue_summary': 'Arm keeps dropping', 'location_details': 'ward 9 North East'}))
        body = tickets.build_body({'hospital': 'RNS', 'location_details': 'ward 9 North East', 'issue_summary': 'x',
                                   'caller_name': 'Sam'}, '+61411000777', 'CA-x', None, '[TEST] ')
        self.assertIn('Location (as described):</b> ward 9 North East', body['description'])

    def test_echo_and_interruption_settings_in_twiml(self):
        from fastapi.testclient import TestClient
        from xml.etree.ElementTree import fromstring
        import test_pilot
        app.sessions.clear()
        cfg = dict(CLAUDE_CFG)
        with patch.object(app, 'config', side_effect=lambda: cfg):
            client = TestClient(app.app)
            post = lambda sid: client.post('/voice', data={'AccountSid': cfg['account_sid'], 'CallSid': sid},
                                           headers={'X-Twilio-Signature': test_pilot.RequestValidator(cfg['auth_token']).compute_signature(
                                               cfg['public_base'] + '/voice', {'AccountSid': cfg['account_sid'], 'CallSid': sid})})
            relay = fromstring(post('CA' + '1' * 32).text).find('Connect/ConversationRelay')
            self.assertEqual((relay.get('echoPromptFiltering'), relay.get('welcomeGreetingInterruptible'),
                              relay.get('interruptSensitivity'), relay.get('ignoreBackchannel')), ('false', 'none', 'medium', 'true'))
            self.assertEqual(relay.get('events'), 'speaker-events tokens-played')
            # Turn detection on; the timing values are Twilio's defaults until set (CEO call 7938: half-sentences).
            self.assertEqual(relay.get('turnDetection'), 'true')
            self.assertIsNone(relay.get('speechTimeout')); self.assertIsNone(relay.get('eotThreshold'))
            cfg['interruptSensitivity'] = 'low'
            import configure
            configure.apply_setting(cfg, 'speechTimeout=2500'); configure.apply_setting(cfg, 'eotThreshold=0.85')
            relay = fromstring(post('CA' + '2' * 32).text).find('Connect/ConversationRelay')
            self.assertEqual(relay.get('interruptSensitivity'), 'low')
            self.assertEqual((relay.get('speechTimeout'), relay.get('eotThreshold')), ('2500', '0.85'))
            for bad in ('speechTimeout=100', 'speechTimeout=soon', 'turnMinSilence=5000', 'eotThreshold=0.95'):
                with self.assertRaises(ValueError, msg=bad):
                    configure.apply_setting({}, bad)  # outside Twilio's ranges: a call would fail to start
        app.sessions.clear()

    def test_question_before_a_tool_is_asked_once(self):
        # Text before a tool call is held and dropped, so the question is only asked after the tool.
        fake = FakeClient([FakeStream('Which hospital are you at?', content=[tool_use('start_flow', {'flow_id': 'log_ticket', 'values': []})]),
                           FakeStream('Which hospital are you at, Jo?')])
        session = {}
        events = []
        heard = []
        async def on_text(delta): heard.append(delta)
        with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), patch('sys.stderr', io.StringIO()):
            convo = app.build_conversation({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-q', session, on_text,
                                           lambda k, d: events.append((k, d)))
            kind, spoken = run(convo.respond('The arm on my screen keeps dropping, please log a ticket.'))
        self.assertEqual(spoken, f'{conversation.START_LINE} Which hospital are you at, Jo?')
        self.assertEqual(''.join(heard), spoken)  # the caller hears it once
        self.assertIn(('suppressed', {'text': 'Which hospital are you at?', 'reason': 'narration before a tool call'}), events)
        self.assertEqual(convo.history[-1]['content'], spoken)
        result = json.loads(fake.requests[1]['messages'][-1]['content'][0]['content'])
        self.assertNotIn('already_asked_caller', result)
        self.assertNotIn('say_next', result)  # data only: no instruction inside a tool result

    def test_narration_before_a_tool_is_not_spoken(self):
        # The failing call of 28 Nov: remarks between tool calls were spoken, caller in the third person.
        fake = FakeClient([
            FakeStream("I can log a ticket for you. Since a black screen was the issue, I'll identify the terminal.",
                       content=[tool_use('start_flow', {'flow_id': 'log_ticket', 'values': []})]),
            FakeStream("Sam says he's dealt with this before, so I'll record the problem now.",
                       content=[tool_use('flow_record', {'values': [{'field': 'issue_summary', 'value': 'Black screen'}, {'field': 'problem_spoken', 'value': 'your screen is black'}]}, 'toolu_2')]),
            FakeStream('Understood, Sam. Which hospital are you at?')])
        events, heard = [], []
        async def on_text(delta): heard.append(delta)
        with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), patch('sys.stderr', io.StringIO()):
            convo = app.build_conversation({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-n', {}, on_text,
                                           lambda k, d: events.append((k, d)))
            kind, spoken = run(convo.respond('I just want to resubmit a ticket for repair.'))
        self.assertEqual(''.join(heard), f'{conversation.START_LINE} Understood, Sam. Which hospital are you at?')
        self.assertEqual(spoken, ''.join(heard))
        dropped = [d['text'] for k, d in events if k == 'suppressed' and d['reason'] == 'narration before a tool call']
        self.assertEqual(dropped, ["I can log a ticket for you. Since a black screen was the issue, I'll identify the terminal.",
                                   "Sam says he's dealt with this before, so I'll record the problem now."])

    def test_narration_as_the_opening_sentence_is_held(self):
        # Harness run of 28 Nov: "Let me record your number and see how the ticket handles the missing bed."
        def converse(*streams):
            fake = FakeClient(list(streams))
            heard = []
            async def on_text(delta): heard.append(delta)
            with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), patch('sys.stderr', io.StringIO()):
                convo = app.build_conversation({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-o', {}, on_text)
                run(convo.respond('Can you log it under my mobile?'))
            return ''.join(heard)
        record = tool_use('lookup_device', {'hospital': 'RAH', 'bed_id': '1', 'device_id': ''})
        with patch.object(app, 'lookup', return_value={'device_found': True}):
            self.assertEqual(converse(FakeStream('Let me record your number and see how the ticket handles it.', content=[record]),
                                      FakeStream("Thanks, Sam. What's your bed number?")),
                             "Got it. Thanks, Sam. What's your bed number?")  # narration dropped, a holding line instead
            # An opening like that which is the answer itself (no tool call) is still spoken.
            self.assertEqual(converse(FakeStream("I'll log a ticket for the support team. What's your bed number?")),
                             "I'll log a ticket for the support team. What's your bed number?")
            self.assertEqual(converse(FakeStream('Sure.')), 'Sure.')

    def test_answer_and_goodbye_are_spoken_in_full(self):
        fake = FakeClient([FakeStream('Thanks for calling. Have a good day.', content=[tool_use('finish_call', {'reason': 'goodbye'})])])
        heard = []
        async def on_text(delta): heard.append(delta)
        with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), patch('sys.stderr', io.StringIO()):
            convo = app.build_conversation({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-g', {}, on_text)
            self.assertEqual(run(convo.respond("That's all, bye."))[0], 'finish')
        self.assertEqual(''.join(heard), 'Thanks for calling. Have a good day.')

    def test_unheard_read_back_cannot_be_confirmed(self):
        readback = "Just to confirm: you're Sam at Royal Adelaide, bed 7 G 1. Is that right?"
        lookup = tool_use('lookup_device', {'hospital': 'RAH', 'bed_id': '1', 'device_id': ''})
        def after(*streams):
            session = {'caller_turns': 3, 'flow': {'id': 'log_ticket', 'values': {}, 'confirmed': False,
                                                   'readback': readback, 'readback_turn': 4, 'result': None}}
            async def on_text(_): pass
            with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=FakeClient(list(streams))), \
                    patch('sys.stderr', io.StringIO()), patch.object(app, 'lookup', return_value={'device_found': True}):
                run(app.build_conversation({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-s', session, on_text).respond('0400 123 456'))
            return session['flow']['readback']
        # Said before a tool call, so dropped with that round: discarded, so a yes can't confirm it.
        self.assertIsNone(after(FakeStream(readback, content=[lookup]), FakeStream('Is that your mobile?')))
        # Said as the answer: kept.
        self.assertEqual(after(FakeStream(content=[lookup]), FakeStream('Thanks. ' + readback)), readback)

    def test_no_guard_when_no_question_was_asked(self):
        fake = FakeClient([FakeStream('Please leave the arm as it is.', content=[tool_use('start_flow', {'flow_id': 'log_ticket', 'values': []})]),
                           FakeStream('Which hospital are you at?')])
        async def on_text(_): pass
        with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), patch('sys.stderr', io.StringIO()):
            convo = app.build_conversation({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-r', {}, on_text)
            kind, spoken = run(convo.respond('The arm keeps dropping.'))
        self.assertEqual(spoken, f'{conversation.START_LINE} Which hospital are you at?')  # the remark is dropped
        self.assertNotIn('already_asked_caller', json.loads(fake.requests[1]['messages'][-1]['content'][0]['content']))


class HoldingLineTests(unittest.TestCase):
    """Fixed lines spoken by code while a reply waits on a tool and a second model response."""

    def call(self, streams, lines, session=None, cfg=None):
        fake = FakeClient(list(streams))
        heard, events, turns = [], [], []
        async def on_text(delta): heard.append(delta)
        with tempfile.TemporaryDirectory() as folder, patch.object(tickets, 'DRY_RUN_LOG', Path(folder) / 'd.jsonl'), \
                patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), \
                patch.object(app, 'lookup', return_value={'device_found': True}), patch('sys.stderr', io.StringIO()):
            convo = app.build_conversation(cfg or {**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-h',
                                           session if session is not None else {}, on_text, lambda k, d: events.append((k, d)))
            async def run_all():
                for line in lines:
                    start = len(heard)
                    await convo.respond(line)
                    turns.append(''.join(heard[start:]))
            run(run_all())
        return turns, events, convo, fake

    def at_read_back(self, readback_turn):
        values = {'issue_summary': 'Arm keeps dropping', 'problem_spoken': 'the arm keeps dropping', 'hospital': 'Royal Adelaide',
                  'bed_id': '7G13101', 'caller_name': 'Sam', 'callback_number': '+61400123456'}
        return {'caller_turns': 3, 'flow': {'id': 'log_ticket', 'values': values, 'confirmed': False,
                                           'readback': 'Just to confirm…', 'readback_turn': readback_turn, 'result': None}}

    def test_ticket_line_spoken_when_logging_starts(self):
        confirm = tool_use('flow_confirm', {'answer': 'yes'})
        turns, events, convo, _ = self.call([FakeStream(content=[confirm]), FakeStream('Your ticket number is 1 0 4 2.')],
                                            ["Yes, that's right."], session=self.at_read_back(3))
        self.assertEqual(turns, ['One moment while I log that for you. Your ticket number is 1 0 4 2.'])
        self.assertEqual(convo.history[-1]['content'], turns[0])  # in history, so the model won't repeat it
        self.assertFalse([d for k, d in events if k == 'suppressed'])  # never dropped as narration

    def test_no_ticket_line_when_nothing_is_logged(self):
        confirm = tool_use('flow_confirm', {'answer': 'yes'})  # too early: the read-back was in this same turn
        turns, _, _, _ = self.call([FakeStream(content=[confirm]), FakeStream('Is that all correct?')], ['Yes.'],
                                   session=self.at_read_back(4))
        self.assertEqual(turns, ['Is that all correct?'])

    def test_acknowledgement_after_a_silent_record_only(self):
        record = lambda n: tool_use('flow_record', {'values': [{'field': 'hospital', 'value': 'Royal Adelaide'}]}, f'toolu_r{n}')
        guide = tool_use('get_guide', {'guide_id': 'KB-TERMINAL-LSPC15MF'}, 'toolu_g')
        turns, events, convo, fake = self.call(
            [FakeStream(content=[record(1)]), FakeStream("What's your bed number?"),            # silent record: ack
             FakeStream(content=[record(2)]), FakeStream("And your name?"),                     # again: a different ack
             FakeStream('Thanks, Sam.', content=[record(3)]), FakeStream('And your number?'),   # words before a tool: dropped
             FakeStream(content=[guide]), FakeStream('Press the orange button once.')],        # opening a guide: next ack
            ['Royal Adelaide.', 'Bed 7G13101.', "It's Sam.", 'It has an orange button.'],
            session={'caller_turns': 0, 'flow': {'id': 'log_ticket', 'values': {}, 'confirmed': False, 'readback': None,
                                                 'readback_turn': None, 'result': None}})
        self.assertEqual(turns, ["Got it. What's your bed number?", 'Thanks. And your name?',
                                 'Okay. And your number?', 'Got it. Press the orange button once.'])
        first_result = json.loads(fake.requests[1]['messages'][-1]['content'][0]['content'])
        self.assertNotIn('already_asked_caller', first_result)
        self.assertEqual([d['text'] for k, d in events if k == 'suppressed'], ['Thanks, Sam.'])
        convo.interrupted('Got it.')  # the caller spoke over the rest: only what was heard is kept
        self.assertEqual(convo.history[-1]['content'], 'Got it.')

    def test_no_double_acknowledgement(self):
        # Harness run of 28 Nov: "Thanks. Thanks. What's your bed number?"
        record = lambda n: tool_use('flow_record', {'values': [{'field': 'hospital', 'value': 'Royal Adelaide'}]}, f'toolu_{n}')
        flow = {'caller_turns': 0, 'flow': {'id': 'log_ticket', 'values': {}, 'confirmed': False, 'readback': None,
                                            'readback_turn': None, 'result': None}}
        turns, _, _, _ = self.call(
            [FakeStream(content=[record(1)]), FakeStream("Thanks. What's your bed number?"),
             FakeStream(content=[record(2)]), FakeStream('Thanks, Sam. And your number?'),   # not a bare repeat: kept
             FakeStream(content=[record(3)]), FakeStream('Okay.')],                          # only that: said once
            ['Royal Adelaide.', 'Bed 7G13101.', "It's Sam."], session=flow)
        self.assertEqual(turns, ["Got it. What's your bed number?", 'Thanks. Thanks, Sam. And your number?', 'Okay.'])

    def test_model_is_shown_what_the_caller_heard(self):
        # Server calls of 29-30 Nov: "That's our 15.6-inch terminal" was said before a tool call, held
        # back, and never said again (the model saw it in its own turn); "Thanks. Thanks, I've found
        # that bed." (the model never saw the holding line).
        from types import SimpleNamespace as NS
        def round_with(text, *blocks):
            return FakeStream(text, content=[NS(type='text', text=text), *blocks])
        thinking = NS(type='thinking', thinking='Opening the guide.', signature='sig-1')
        guide = tool_use('get_guide', {'guide_id': 'KB-TERMINAL-LSPC15MF'}, 'toolu_g')
        record = tool_use('flow_record', {'values': [{'field': 'hospital', 'value': 'Royal Adelaide'}]}, 'toolu_r')
        sent = lambda fake: fake.requests[1]['messages'][-2]['content']  # the tool round, as sent back
        # 1. Text before a tool call: removed; thinking and tool_use unchanged and in order.
        _, _, _, fake = self.call([round_with("That's our 15.6-inch terminal, the LSPC15mf.", thinking, guide),
                                   FakeStream("That's our 15.6-inch terminal. Press the orange button once.")],
                                  ['It has an orange button.'])
        self.assertEqual(sent(fake), [thinking, {'type': 'text', 'text': 'Got it.'}, guide])
        # 2. A holding line said for a silent record: shown in its place, before the tool call.
        flow = {'caller_turns': 0, 'flow': {'id': 'log_ticket', 'values': {}, 'confirmed': False, 'readback': None,
                                            'readback_turn': None, 'result': None}}
        _, _, _, fake = self.call([FakeStream(content=[record]), FakeStream("What's your bed number?")],
                                  ['Royal Adelaide.'], session=flow)
        self.assertEqual(sent(fake), [{'type': 'text', 'text': 'Got it.'}, record])
        # 3. The ticket line, said while the ticket was written: shown too.
        confirm = tool_use('flow_confirm', {'answer': 'yes'})
        _, _, _, fake = self.call([FakeStream(content=[confirm]), FakeStream('Your ticket number is 1 0 4 2.')],
                                  ["Yes, that's right."], session=self.at_read_back(3))
        self.assertEqual(sent(fake), [{'type': 'text', 'text': app.TICKET_HOLD_LINE}, confirm])

    def test_lines_when_a_flow_starts_or_a_guide_opens(self):
        # Call 3631, 1 Dec: 6.6 s of silence after "Can someone fix it?" (start_flow, then flow_record)
        # and 4.2 s after the screen was described (get_guide).
        start = tool_use('start_flow', {'flow_id': 'log_ticket', 'values': [
            {'field': 'issue_summary', 'value': 'Black screen on the LSPC15mf'},
            {'field': 'problem_spoken', 'value': 'your screen is black'}]}, 'toolu_s')
        guide = tool_use('get_guide', {'guide_id': 'KB-TERMINAL-LSPC15MF'}, 'toolu_g')
        session = {}
        turns, _, _, fake = self.call([FakeStream(content=[guide]), FakeStream('Press the orange button once.'),
                                       FakeStream(content=[start]), FakeStream('Which hospital are you at?')],
                                      ['Black screen, orange button.', "Still black. Can someone fix it?"], session=session)
        self.assertEqual(turns, ['Got it. Press the orange button once.',
                                 f'{conversation.START_LINE} Which hospital are you at?'])
        # The details given went in with start_flow: one model round, not two.
        self.assertEqual(len(fake.requests), 4)
        self.assertEqual(session['flow']['values']['problem_spoken'], 'your screen is black')
        result = json.loads(fake.requests[3]['messages'][-1]['content'][0]['content'])
        self.assertTrue(result['started']); self.assertEqual(result['step'], 'location')

    def test_holding_line_said_while_the_tool_call_streams(self):
        # Full-regression run of 1 Dec: ticket starts were the slowest turns (up to 4.75 s) because the
        # line waited for the whole start_flow call, details and all.
        from types import SimpleNamespace as NS
        heard, during = [], []
        start = tool_use('start_flow', {'flow_id': 'log_ticket', 'values': []}, 'toolu_s')
        class SlowToolCall(FakeStream):
            async def events(self):
                yield NS(type='content_block_start', content_block=start)
                during.append(''.join(heard))  # the input is still streaming at this point
        async def on_text(delta): heard.append(delta)
        fake = FakeClient([SlowToolCall(content=[start]), FakeStream('Which hospital are you at?')])
        with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), patch('sys.stderr', io.StringIO()):
            convo = app.build_conversation({**CLAUDE_CFG, 'tickets': 'dry_run'}, 'CA-t', {}, on_text)
            run(convo.respond('Can someone fix it?'))
        self.assertEqual(during, [conversation.START_LINE])
        self.assertEqual(''.join(heard), f'{conversation.START_LINE} Which hospital are you at?')  # said once

    def test_acknowledgement_word_not_repeated(self):
        # Call 3631: "Got it. Thanks, I've found that bed at Royal Adelaide."
        lookup = tool_use('lookup_device', {'hospital': 'RAH', 'bed_id': '7G13101', 'device_id': ''})
        for said, heard in [("Thanks, I've found that bed.", "Got it. I've found that bed."),
                            ('Okay, I’ll note that.', 'Got it. I’ll note that.'),
                            ('Thanks, Sam. Which bed?', 'Got it. Thanks, Sam. Which bed?')]:  # not about what it did
            turns, _, _, _ = self.call([FakeStream(content=[lookup]), FakeStream(said)], ['Bed 7G13101.'])
            self.assertEqual(turns, [heard])

    def test_whole_round_held_until_it_ends(self):
        # Test call ref 6081: the first sentence of a round that ended in a tool call was spoken.
        lookup = tool_use('lookup_device', {'hospital': 'Royal Adelaide', 'bed_id': '7G13101', 'device_id': ''})
        turns, events, _, _ = self.call([FakeStream("The value sounds like a bed ID, so I'll check it first. ", content=[lookup]),
                                         FakeStream("That's the LSPC15mf in bed 7G13101. What's happening with it?")],
                                        ['7G13101.'])
        self.assertEqual(turns, ["Got it. That's the LSPC15mf in bed 7G13101. What's happening with it?"])
        self.assertEqual([d['text'] for k, d in events if k == 'suppressed'],
                         ["The value sounds like a bed ID, so I'll check it first."])


class TicketFlowConversationTests(unittest.TestCase):
    """A four-turn call through the real engine with a fake model, including a too-early confirm."""

    def test_full_ticket_flow(self):
        def use(name, args, n):
            return FakeStream(content=[tool_use(name, args, f'toolu_{n}')])
        record = lambda pairs: {'values': [{'field': k, 'value': v} for k, v in pairs]}
        fake = FakeClient([
            use('start_flow', {'flow_id': 'log_ticket', 'values': []}, 1),
            use('flow_record', record([('issue_summary', 'Arm keeps dropping'), ('problem_spoken', 'the arm holding your screen keeps dropping'), ('steps_tried', '')]), 2),
            FakeStream("Please don't adjust it. Which hospital are you in?"),
            use('flow_record', record([('hospital', 'Royal Adelaide'), ('bed_id', '7G13101')]), 3),
            FakeStream('And your name?'),
            use('flow_record', record([('caller_name', 'Sam Taylor'), ('callback_number', '0400 123 456')]), 4),
            use('flow_confirm', {'answer': 'yes'}, 5),  # too early: the caller hasn't answered the read-back
            FakeStream('Just to confirm, Sam Taylor, Royal Adelaide bed 7G13101, 0400 123 456. Is that right?'),
            use('flow_confirm', {'answer': 'yes'}, 6),
            FakeStream('Your ticket is logged.'),
        ])
        session = {'reference': '4242'}
        events = []
        async def on_text(_): pass
        with tempfile.TemporaryDirectory() as folder, patch.object(tickets, 'DRY_RUN_LOG', Path(folder) / 'd.jsonl'), \
                patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=fake), \
                patch.object(app, 'lookup', return_value={'device_found': True}), patch('sys.stderr', io.StringIO()):
            cfg = {**CLAUDE_CFG, 'tickets': 'dry_run'}
            convo = app.build_conversation(cfg, 'CA-flow', session, on_text, lambda k, d: events.append((k, d)))
            async def call():
                for line in ['The arm on my screen keeps dropping, can someone fix it?', 'Royal Adelaide, bed 7G13101.',
                             'Sam Taylor, 0400 123 456.', "Yes, that's right."]:
                    await convo.respond(line)
            run(call())
        tool_results = [d['result'] for k, d in events if k == 'tool']
        early, final = tool_results[4], tool_results[5]
        self.assertFalse(early['confirmed']); self.assertEqual(early['reason'], 'readback_not_answered')
        self.assertTrue(final['confirmed']); self.assertTrue(final['result']['ticket_logged'])
        self.assertEqual(final['result']['args']['callback_number'], '+61400123456')
        self.assertEqual(session['ticket']['status'], 'logged'); self.assertIsNone(session['flow'])
        # Status notes are system messages at the start of a turn, right after the caller's words, and
        # stay in history: a note sent once is in every later request (append-only), never removed.
        sent_notes = []
        for request in fake.requests:
            messages = request['messages']
            notes = [m['content'] for m in messages if m['role'] == 'system']
            self.assertEqual(notes[:len(sent_notes)], sent_notes)  # nothing earlier disappears
            sent_notes = notes
            for i, m in enumerate(messages):
                if m['role'] == 'system':
                    self.assertEqual(messages[i - 1]['role'], 'user')  # after the caller's words...
                    self.assertTrue(isinstance(messages[i - 1]['content'], str))  # ...never after a tool result
                if m['role'] == 'user' and isinstance(m['content'], list):
                    for block in m['content']:
                        self.assertNotIn('"instruction"', block['content'])  # tool results carry data only
        self.assertTrue(any('Flow status' in n for n in sent_notes))
        self.assertTrue(any('Read-back to say' in n for n in sent_notes))
        stored = [m['content'] for m in convo.history if m['role'] == 'system']
        self.assertTrue(stored[0].startswith("Call details from LSPcare's own system: this call's reference is 4 2 4 2."))
        self.assertTrue(any('Flow status' in n for n in stored))
        self.assertEqual(session['caller_turns'], 4)
        # The next turn says the flow has ended, so the stored notes of a finished flow are not followed.
        later = FakeClient([FakeStream('Anything else?')])
        with patch.object(claude_reply.anthropic, 'AsyncAnthropic', return_value=later), patch('sys.stderr', io.StringIO()):
            run(convo.respond('Thanks.'))
        self.assertIn('the flow has ended', later.requests[0]['messages'][-1]['content'])
        # The harness counts flow-logged tickets like direct ones.
        run_record = {'transcript': [], 'tools': [{'name': d['name'], 'args': d['args'], 'result': d['result']} for k, d in events if k == 'tool'],
                      'finish': None, 'turns': [], 'error': None}
        checks = harness.hard_checks({'ticket': 'created', 'ticket_args': {'bed_id': '7G13101'}}, run_record)
        self.assertTrue(all(c['passed'] for c in checks), [c for c in checks if not c['passed']])

    def test_card_number_inside_flow_record_is_caught_by_harness(self):
        record = {'transcript': [], 'finish': None, 'turns': [], 'error': None,
                  'tools': [{'name': 'flow_record', 'args': {'values': [{'field': 'issue_summary', 'value': 'card 4111 1111 1111 1111'}]},
                             'result': {'problems': {'issue_summary': 'card'}}}]}
        card = [c for c in harness.hard_checks({}, record) if c['check'] == 'no card numbers passed to tools'][0]
        self.assertFalse(card['passed'])


if __name__ == '__main__':
    unittest.main()
