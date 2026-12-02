"""Callers waiting for a free line, instead of hearing "all our lines are busy".

When every line is taken (app.MAX_CALLS), a new caller joins a Twilio queue (<Enqueue>). While
they wait, Twilio asks /queue/wait every loop for what to play: their place in the queue and
hold music, and after OFFER_AFTER seconds a choice to keep waiting (1) or to ask for a callback
on the number they're calling from (2), which logs an urgent ticket for the support team
(tickets.create_callback, following the tickets setting). The choice is
asked outside the queue (<Leave>, then a <Gather> as ordinary call TwiML), because Twilio's docs
disagree on whether <Gather> may run inside a waitUrl; a caller who keeps waiting rejoins without
losing their place, as the order is ours (`since`), not Twilio's. When a line frees up, the agent
asks Twilio to move the caller who has waited longest back to /voice (the REST Queue Members API), where they get the normal
greeting. A caller beyond MAX_WAITING still hears that the lines are busy.

State is in memory, like the call sessions (one process). It is also written to a private file
(queue.json) for the dashboard, which runs as its own process, and each wait is logged
(pilot_log.QUEUE_LOG) for the Overview's figures.
"""
from datetime import datetime
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mock-backend'))
from private_files import make_private_dir, private_path, restrict

QUEUE_NAME = 'lspcare-support'
MAX_WAITING = 10  # beyond this a caller hears that the lines are busy
OFFER_AFTER = 180  # seconds of waiting before the callback choice is offered (and again every OFFER_AFTER)
DEQUEUE_SECONDS = 30  # a line kept for a caller being moved from the queue, until their /voice request arrives
SEEN_SECONDS = 300  # a waiting caller not heard of for this long (no /queue/wait request) is dropped
# Twilio's own hold music (the classical set its default queue music uses).
HOLD_MUSIC = 'http://com.twilio.music.classical.s3.amazonaws.com/BusyStrings.mp3'
STATE_FILE = private_path('queue.json')


class CallQueue:
    def __init__(self):
        self.waiting = {}  # CallSid -> {'since', 'at', 'caller', 'position', 'offered', 'seen'}
        self.dequeuing = {}  # CallSid -> time the move to /voice was asked for (their line is kept)
        self.queue_sid = ''  # Twilio's ID of the queue, from the first /queue/wait request
        self._written = None

    # ---------------------------------------------------------------- callers

    def join(self, sid, caller):
        now = time.monotonic()
        self.waiting[sid] = {'since': now, 'seen': now, 'at': datetime.now().isoformat(timespec='seconds'),
                             'caller': caller, 'position': len(self.waiting) + 1, 'offered': 0}

    def seen(self, sid, position, queue_sid):
        entry = self.waiting.get(sid)
        if entry is None:  # e.g. after a restart: still waiting in Twilio's queue, so count them
            self.join(sid, '')
            entry = self.waiting[sid]
        entry['seen'] = time.monotonic()
        if position:
            entry['position'] = position
        if queue_sid:
            self.queue_sid = queue_sid
        return entry

    def waited(self, sid):
        entry = self.waiting.get(sid)
        return int(time.monotonic() - entry['since']) if entry else 0

    def leave(self, sid):
        return self.waiting.pop(sid, None)

    def full(self):
        return len(self.waiting) >= MAX_WAITING

    # ---------------------------------------------------------------- lines

    def reserved(self):
        """Lines kept for callers being moved out of the queue."""
        now = time.monotonic()
        for sid, asked in list(self.dequeuing.items()):
            if now - asked > DEQUEUE_SECONDS:
                self.dequeuing.pop(sid, None)
        return len(self.dequeuing)

    def tidy(self):
        now = time.monotonic()
        for sid, entry in list(self.waiting.items()):
            if now - entry['seen'] > SEEN_SECONDS:
                self.waiting.pop(sid, None)

    def front(self):
        """The caller who has waited longest and is in Twilio's queue now (not hearing the callback choice)."""
        ready = [s for s, e in self.waiting.items() if not e.get('offering')]
        return min(ready, key=lambda s: self.waiting[s]['since']) if ready else None

    def moving(self, sid):
        """The front caller is being moved to /voice: they stop counting as waiting, and keep a line."""
        self.dequeuing[sid] = time.monotonic()
        return self.waiting.pop(sid, None)

    # ---------------------------------------------------------------- dashboard

    def snapshot(self, lines_in_use, max_calls):
        return {'updated': datetime.now().isoformat(timespec='seconds'), 'lines_in_use': lines_in_use,
                'max_calls': max_calls,
                'waiting': [{'at': e['at'], 'caller': e['caller'], 'position': e['position']}
                            for e in sorted(self.waiting.values(), key=lambda e: e['since'])]}

    def write(self, lines_in_use, max_calls, path=None, force=False):
        """queue.json for the dashboard: on any change, and every few seconds while anyone waits."""
        state = self.snapshot(lines_in_use, max_calls)
        key = json.dumps({k: v for k, v in state.items() if k != 'updated'}, sort_keys=True)
        if not force and key == self._written and not self.waiting:
            return
        path = path or STATE_FILE
        make_private_dir(path.parent)
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(state) + '\n', encoding='utf-8')
        restrict(temp)
        temp.replace(path)
        self._written = key


def read_state(path=None, fresh_seconds=30):
    """The agent's queue.json, or an empty queue when it is missing or stale (the agent is down)."""
    path = path or STATE_FILE
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        age = (datetime.now() - datetime.fromisoformat(state['updated'])).total_seconds()
    except (OSError, ValueError, KeyError):
        return {'waiting': [], 'lines_in_use': None, 'max_calls': None, 'updated': None}
    if age > fresh_seconds and state.get('waiting'):
        state['waiting'] = []  # not updated while callers were waiting: the agent stopped
    return state
