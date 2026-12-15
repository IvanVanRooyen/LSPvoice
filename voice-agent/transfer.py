"""Transfer to the support line when a caller explicitly asks for a person (CEO, 13 Dec 2026).

How a transfer runs:
1. The agent may call transfer_to_support only while transfers are on, a support number is set and it is
   within support hours (8:30 am to 5 pm Brisbane time, Monday to Friday; or always, for testing). That is
   decided once per call, at its start, so the tools and prompt stay the same for the whole call.
2. The call's AI part ends; /end returns dial_twiml: a fixed line to the caller, then Twilio rings the support
   number for transfer_ring_seconds, playing whoever answers a short whisper (whisper_twiml) first.
3. Twilio reports the outcome to /transfer/done: answered, or (no answer, busy, failed) a callback ticket,
   not urgent (project lead, 14 Dec), and NO_ANSWER_WORDS to the caller.
Twilio counts any answer as answered, a recorded greeting or voicemail too, so the support number must ring
staff phones directly. Settings (dashboard, Transfer to support): transfer, transfer_number, transfer_hours,
transfer_ring_seconds, transfer_whisper, transfer_caller_id.
"""
from datetime import datetime, time as clock_time
from xml.etree.ElementTree import Element, SubElement, tostring
from zoneinfo import ZoneInfo

import configure

SUPPORT_ZONE = ZoneInfo('Australia/Brisbane')  # the support team's hours are Brisbane time
CALLER_ZONE = ZoneInfo('Australia/Sydney')     # callers (Royal North Shore) hear the hours in Sydney time
OPENS, CLOSES = clock_time(8, 30), clock_time(17, 0)
RING_SECONDS = 30

PUTTING_THROUGH = "Putting you through to our support team now. If nobody's free, we'll arrange a callback."
NO_ANSWER_WORDS = ("Sorry, nobody from the support team is free right now. We've logged a callback request, "
                   "and they'll call you back on this number.")
NO_ANSWER_NO_NUMBER = ("Sorry, nobody from the support team is free right now, and I couldn't see a number to call "
                       "you back on. Please call again later.")
NO_ANSWER_NO_TICKET = "Sorry, nobody from the support team is free right now. Please call again later."


def number(cfg):
    return configure.au_number((cfg or {}).get('transfer_number') or '')


def enabled(cfg):
    return (cfg or {}).get('transfer', 'off') == 'on' and bool(number(cfg))


def support_open(now=None):
    local = (now or datetime.now(SUPPORT_ZONE)).astimezone(SUPPORT_ZONE)
    return local.weekday() < 5 and OPENS <= local.time() < CLOSES


def available(cfg, now=None):
    """Whether a transfer may be offered now: on, a number set, and within support hours (or hours 'always')."""
    return enabled(cfg) and ((cfg or {}).get('transfer_hours', 'business') == 'always' or support_open(now))


def _said(moment):
    hour = moment.hour % 12 or 12
    return (f'{hour}:{moment.minute:02d}' if moment.minute else f'{hour}') + (' am' if moment.hour < 12 else ' pm')


def hours_for_callers(now=None):
    """The support hours in Sydney time on this date: "8:30 am to 5 pm", or "9:30 am to 6 pm" in NSW summer time."""
    day = (now or datetime.now(SUPPORT_ZONE)).astimezone(SUPPORT_ZONE).date()
    opens = datetime.combine(day, OPENS, SUPPORT_ZONE).astimezone(CALLER_ZONE)
    closes = datetime.combine(day, CLOSES, SUPPORT_ZONE).astimezone(CALLER_ZONE)
    return f'{_said(opens)} to {_said(closes)}'


def ring_seconds(cfg):
    try:
        return min(60, max(10, int((cfg or {}).get('transfer_ring_seconds') or RING_SECONDS)))
    except ValueError:
        return RING_SECONDS


TRANSFER_NOW = '''Only if the caller explicitly asks to speak to a person (a person, a human, a staff member,
someone real, a manager), ask once: "Would you like me to put you through to our support team?" If they say
yes, call transfer_to_support with a short summary for the staff member who answers: the hospital, the ward
and bed if known, and the problem, in under 25 words, never card or bank details. Say nothing yourself then:
the system tells them they're being put through. A caller who is confused, unhappy or repeating themselves
but hasn't asked for a person is not asking for one: keep helping, and don't offer a transfer. A clinical
need is never transferred: use the nurse-call redirect.'''
TRANSFER_CLOSED = '''If the caller explicitly asks to speak to a person: the support team takes calls from {hours},
Monday to Friday, so you can't put them through now. Say so kindly, and {instead}.'''
TRANSFER_OFF = '''You can't transfer calls to a person. If the caller asks for one, {instead}.'''
WITH_TICKETS = ('offer to log a ticket so the team can follow up, or a callback request (a ticket asking them '
                'to call back)')
WITHOUT_TICKETS = 'suggest they call again later'


def prompt_section(cfg, now_available, tickets_on, now=None):
    """The agent's instructions about speaking to a person, for this call."""
    instead = WITH_TICKETS if tickets_on else WITHOUT_TICKETS
    if now_available:
        return TRANSFER_NOW
    if enabled(cfg):
        return TRANSFER_CLOSED.replace('{hours}', hours_for_callers(now)).replace('{instead}', instead)
    return TRANSFER_OFF.replace('{instead}', instead)


def _say(parent, text, cfg, say_voice, for_voice):
    say = SubElement(parent, 'Say', language='en-AU', voice=str((cfg or {}).get('say_voice') or say_voice))
    say.text = for_voice(text)


def dial_twiml(cfg, base, words, caller_number, our_number, say_voice, for_voice):
    """What the caller hears and what Twilio dials: the fixed line, then the support number with the whisper."""
    root = Element('Response')
    if words:  # already said in the agent's voice when empty
        _say(root, words, cfg, say_voice, for_voice)
    dial = SubElement(root, 'Dial', timeout=str(ring_seconds(cfg)), action=base + '/transfer/done', method='POST')
    if cfg.get('transfer_caller_id', 'caller') == 'ours' and our_number:
        dial.set('callerId', our_number)
    # 'caller': Twilio's default for a call it forwards is the caller's own number, so nothing is set.
    target = SubElement(dial, 'Number')
    if cfg.get('transfer_whisper', 'on') != 'off':
        target.set('url', base + '/transfer/whisper'); target.set('method', 'POST')
    target.text = number(cfg)
    return tostring(root, encoding='unicode')


def whisper_text(summary, reference_spoken):
    text = 'LSPvoice transfer.'
    if summary:
        text += ' ' + summary.rstrip('.') + '.'
    if reference_spoken:
        text += f' Call reference {reference_spoken}.'
    return text


def whisper_twiml(text, cfg, say_voice, for_voice):
    root = Element('Response')
    _say(root, text, cfg, say_voice, for_voice)
    return tostring(root, encoding='unicode')
