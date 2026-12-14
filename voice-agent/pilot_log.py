"""Staff-pilot call records: reference codes, version stamps and problem reports.

Every call gets a 4-digit reference, spoken at the end of the call, so a staff report can be
matched to its transcript. Each transcript starts with a version stamp (code commit, model
settings, prompt and knowledge fingerprints) so we know which version handled the call.
Problem reports made by voice (report_problem tool) go to private-config/feedback.jsonl.
"""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mock-backend'))
from private_files import private_path, restrict

import claude_reply

REPO = Path(__file__).resolve().parents[1]
FEEDBACK_LOG = private_path('feedback.jsonl')
BUSY_LOG = private_path('busy.jsonl')  # callers turned away because every line was taken
QUEUE_LOG = private_path('queue.jsonl')  # waits in the call queue: joined, answered, gave_up, callback, timed out


def _git_version():
    """Short commit of the running code, with '+changes' if tracked files differ from it."""
    try:
        commit = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=REPO, capture_output=True,
                                text=True, timeout=5, check=True).stdout.strip()
        changed = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=REPO,
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        return commit + ('+changes' if changed else '')
    except (OSError, subprocess.SubprocessError):
        return 'unknown'


def release_version(path=REPO / 'VERSION'):
    """Short commit that git archive wrote into VERSION, or '' outside an export (the file then
    still holds its placeholder). Images are built from git archive, so they carry it."""
    try:
        text = path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''
    return text[:7] if re.fullmatch(r'[0-9a-f]{7,64}', text) else ''


# Taken when the server starts, i.e. the code actually loaded: an image has no git history but
# has VERSION; a development checkout has git.
CODE_VERSION = release_version() or _git_version()


def release_name(path=REPO / 'RELEASE'):
    """The release number (1.0, 1.1 ...) that deploy/make_release.py wrote into RELEASE, or '' outside a release
    (the repository's own file says "unreleased"). Project lead, 15 Dec 2026: releases numbered one step at a time."""
    try:
        text = path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''
    return text if re.fullmatch(r'\d+\.\d+', text) else ''


CODE_RELEASE = release_name()


def _fingerprint(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]


def new_reference(in_use, used_before=()):
    """A 4-digit call reference: never one of a call in progress (in_use), and not one an earlier saved
    call had (used_before) while unused ones are left; once nearly all have been used, only in_use counts."""
    for _ in range(2000):
        reference = f'{secrets.randbelow(10000):04d}'
        if reference not in in_use and reference not in used_before:
            return reference
    while True:
        reference = f'{secrets.randbelow(10000):04d}'
        if reference not in in_use:
            return reference


def spoken(reference):
    return ' '.join(str(reference))


def caller_tail(number):
    digits = re.sub(r'\D', '', str(number or ''))
    return digits[-3:] if len(digits) >= 3 else ''


def version_stamp(cfg, system_text, knowledge_text):
    if cfg.get('provider') == 'anthropic':
        options = claude_reply.request_options(cfg)
        model, effort = options['model'], options['output_config']['effort']
        thinking = options.get('thinking', {}).get('type', 'adaptive')
    else:
        model, effort, thinking = cfg.get('model'), None, None
    return {'code': CODE_VERSION, **({'release': CODE_RELEASE} if CODE_RELEASE else {}), 'model': model, 'effort': effort, 'thinking': thinking,
            'voice': cfg.get('voice'), 'prompt': _fingerprint(system_text), 'knowledge': _fingerprint(knowledge_text)}


def record_report(session, description, sid):
    """report_problem tool: save a staff tester's spoken problem report and flag the call."""
    reference = session.get('reference', '----')
    session['flagged'] = True
    record = {'at': datetime.now().isoformat(timespec='seconds'), 'reference': reference,
              'caller': session.get('caller', ''), 'call': str(sid)[-6:], 'description': str(description)[:1000]}
    FEEDBACK_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = not FEEDBACK_LOG.exists()
    with FEEDBACK_LOG.open('a', encoding='utf-8') as handle:
        if new:
            restrict(FEEDBACK_LOG)
        handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    return {'recorded': True, 'call_reference': spoken(reference)}


def record_busy(caller, in_progress):
    """A caller heard "all our lines are busy": when, the last digits of their number, how many calls were on."""
    record = {'at': datetime.now().isoformat(timespec='seconds'), 'caller': caller, 'in_progress': in_progress}
    BUSY_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = not BUSY_LOG.exists()
    with BUSY_LOG.open('a', encoding='utf-8') as handle:
        if new:
            restrict(BUSY_LOG)
        handle.write(json.dumps(record, ensure_ascii=False) + '\n')


def record_queue(kind, caller, waited, number=None, ticket=None):
    """One event of a caller's wait in the queue (call_queue.py). number: the full number, only for a callback;
    ticket: the callback ticket's number (kind callback_ticket)."""
    record = {'at': datetime.now().isoformat(timespec='seconds'), 'kind': kind, 'caller': caller, 'waited': int(waited)}
    if number:
        record['number'] = number
    if ticket:
        record['ticket'] = ticket
    QUEUE_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = not QUEUE_LOG.exists()
    with QUEUE_LOG.open('a', encoding='utf-8') as handle:
        if new:
            restrict(QUEUE_LOG)
        handle.write(json.dumps(record, ensure_ascii=False) + '\n')


def read_queue(path=None):
    path = Path(path or QUEUE_LOG)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def read_busy(path=None):
    path = Path(path or BUSY_LOG)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def read_reports(path=None):
    path = Path(path or FEEDBACK_LOG)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
