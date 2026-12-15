"""Admin dashboard for the voice agent: live call, calls, reports, reviews, tests, flows,
knowledge, documentation and settings.

    python dashboard.py            opens http://127.0.0.1:8102 in your browser

The dashboard accepts only the Host headers listed in `DASHBOARD_HOSTS`, requires a signed
session cookie (login from `/login`, accounts in accounts.json, managed on the Accounts page, roles owner, admin and
viewer: see auth.py) and keeps the
per-form token that each action verifies. It never shows credentials. Transcripts, reports and
reviews come from the private folder.
"""
import asyncio
from contextlib import suppress
from datetime import datetime
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import statistics
import sys
from urllib.parse import quote, urlencode
from urllib.request import urlopen
import webbrowser

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

import auth
import configure
import flows as flow_engine
import harness
import flow_edit
import issues as issue_store
import knowledge_edit
from knowledge import CORE_LIMIT, DELIVERY, LIBRARY, Library
import pilot_log
import call_queue
import review
import transcripts
import app as voice_app  # the voice agent (named app.py); its defaults are shown on the Settings page
from private_files import make_private_dir, private_path, restrict  # path set up by transcripts

HOST, PORT = '127.0.0.1', 8102
TOKEN = secrets.token_urlsafe(24)  # per-form CSRF token; regenerated on every restart
HERE = Path(__file__).resolve().parent
PILOT_HEALTH = (os.environ.get('LSPVOICE_AGENT_HEALTH') or os.environ.get('LSPCARE_AGENT_HEALTH')
                or 'http://127.0.0.1:8101/health')  # in compose: http://agent:8101/health
# Knowledge, flow and scenario edits change files in the repository. In a container those files are
# part of the image (lost on rebuild, never committed), so the server sets LSPVOICE_EDITING=off and
# edits are made on a development PC, committed, and deployed by rebuilding the image.
EDITING = (os.environ.get('LSPVOICE_EDITING') or os.environ.get('LSPCARE_EDITING') or 'on').lower() != 'off'
EDITING_OFF = ('Editing is off on this server: knowledge, flows and test scenarios are part of the deployed image. '
               'Make the change on a development PC, commit it, and rebuild the image here.')

# Paths that don't require a session (the sign-in flow itself), plus the stylesheets and scripts
# under /static/ (the sign-in page needs them; they hold no data).
PUBLIC_PATHS = frozenset({'/login', '/auth/login', '/auth/logout'})
STATIC = HERE / 'static'
# Whitespace in templates is literal (no trim_blocks): in page content a line break between two
# inline elements shows as a space, so templates keep exactly the whitespace they mean.
TEMPLATES = Environment(loader=FileSystemLoader(HERE / 'templates'), autoescape=select_autoescape(['html']),
                        finalize=lambda value: '' if value is None else value)  # like e(): None shows as nothing
# Each file's URL carries a hash of its contents, so browsers fetch the new version after a deploy.
ASSET_VERSIONS = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:10] for p in STATIC.iterdir() if p.is_file()}


def asset(name):
    return f'/static/{name}?v={ASSET_VERSIONS[name]}'


TEMPLATES.globals['asset'] = asset


def render(template, **context):
    return TEMPLATES.get_template(template).render(**context)


def require_editing():
    if not EDITING:
        raise HTTPException(403, EDITING_OFF)
JOBS = {}  # job id -> {'title', 'command', 'started', 'lines', 'done', 'code'}

app = FastAPI(title='LSPvoice dashboard', docs_url=None, redoc_url=None, openapi_url=None)
app.mount('/static', StaticFiles(directory=STATIC), name='static')


@app.middleware('http')
async def host_and_session(request, call_next):
    try:
        auth_cfg = auth.read_config()
    except ValueError as error:
        return HTMLResponse(f'<h1>Configuration error</h1><p>{escape(str(error))}</p>', status_code=500)
    # DNS-rebinding and misrouting defence: only serve requests whose Host header is one we expect.
    if request.headers.get('host') not in auth_cfg.allowed_hosts:
        return HTMLResponse('Not served at this address.', status_code=403)
    # Parse any session cookie; sets request.state.login / role for every request, even public ones.
    cookie_value = request.cookies.get(auth.SESSION_COOKIE, '')
    login = auth.read_cookie(auth_cfg, cookie_value, auth.current_generation()) if cookie_value else None
    request.state.login = login or ''
    request.state.role = auth_cfg.role_of(login)  # owner, admin or viewer, from the accounts
    token = _current_user.set((request.state.login, request.state.role))
    try:
        if request.url.path in PUBLIC_PATHS or request.url.path.startswith('/static/'):
            return await call_next(request)
        if login is None:
            if request.method == 'GET':
                target = request.url.path
                if request.url.query:
                    target += '?' + request.url.query
                return RedirectResponse(f'/login?next={quote(target)}', status_code=303)
            return HTMLResponse('Sign in required.', status_code=401)
        return await call_next(request)
    finally:
        _current_user.reset(token)


def check_token(token):
    if not secrets.compare_digest(str(token or ''), TOKEN):
        raise HTTPException(403, 'Missing or invalid dashboard token; reload the page.')


def _safe_next(target: str) -> str:
    """Only allow same-site next URLs (start with '/' and not '//') to stop open-redirect abuse."""
    if not target or not target.startswith('/') or target.startswith('//'):
        return '/'
    return target


def _login_html(error: str = '', next_target: str = '/', status: int = 200) -> HTMLResponse:
    return HTMLResponse(render('login.html', error=error, next=next_target), status_code=status)


@app.get('/login')
async def login_page(request: Request, next: str = '/'):
    if request.state.role:  # already signed in: bounce back to where they were going
        return RedirectResponse(_safe_next(next), status_code=303)
    return _login_html('', _safe_next(next))


def _is_https(request):
    """Whether the browser reached us over HTTPS (directly, or through a proxy that says so). The session
    cookie is Secure only then. Production, 10 Dec 2026: the dashboard at http://<VPN address>:8102 got a
    Secure cookie, which browsers drop on plain HTTP (except localhost), so every sign-in landed back on
    the login page with no error."""
    return (request.url.scheme == 'https'
            or request.headers.get('x-forwarded-proto', '').split(',')[0].strip().lower() == 'https')


@app.post('/auth/login')
async def auth_login(request: Request, login: str = Form(''), password: str = Form(''), next: str = Form('/')):
    ip = auth.client_ip(request)
    safe_next = _safe_next(next)
    login = login.strip().lower()  # logins are stored lowercase; "Admin" signs in as admin
    if not auth.rate_limit_allowed(ip):
        auth.audit('login_rate_limited', login=login, ip=ip)
        return _login_html('Too many attempts. Try again in a minute.', safe_next, status=429)
    try:
        cfg = auth.read_config()
    except ValueError as error:
        return HTMLResponse(f'<h1>Configuration error</h1><p>{escape(str(error))}</p>', status_code=500)
    if auth.check_password(cfg, login, password):
        auth.rate_limit_record(ip, success=True)
        cookie_value = auth.sign_cookie(cfg, login, auth.current_generation())
        auth.audit('login_ok', login=login, ip=ip)
        response = RedirectResponse(safe_next, status_code=303)
        response.set_cookie(auth.SESSION_COOKIE, cookie_value, max_age=auth.SESSION_SECONDS,
                            httponly=True, secure=_is_https(request), samesite='lax', path='/')
        return response
    auth.rate_limit_record(ip, success=False)
    auth.audit('login_failed', login=login, ip=ip)
    return _login_html('Wrong username or password.', safe_next, status=401)


@app.post('/auth/logout')
async def auth_logout(request: Request):
    if request.state.login:
        auth.audit('logout', login=request.state.login, ip=auth.client_ip(request))
    response = RedirectResponse('/login', status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE, path='/')
    return response


# ------------------------------------------------------------------ rendering helpers


import contextvars

# Items are (href, name) or (href, name, min_role) where min_role filters by the current user's role.
# The call in progress is not a page in the list: it is the live panel on the right of every page (base.html).
NAV = [('Monitor', [('/', 'Overview'), ('/calls', 'Calls'), ('/reports', 'Reports'), ('/reviews', 'Reviews')]),
       ('Improve', [('/issues', 'Issues'), ('/tests', 'Tests'), ('/flows', 'Flows'), ('/knowledge', 'Knowledge')]),
       ('Reference', [('/docs', 'Documentation')]),
       ('Configure', [('/settings', 'Settings'), ('/admin', 'Accounts', 'owner')])]
NAV_ICONS = {'/': 'home', '/live': 'live', '/calls': 'phone', '/reports': 'flag', '/reviews': 'check', '/issues': 'alert',
             '/tests': 'play', '/flows': 'flow', '/knowledge': 'book', '/docs': 'doc', '/settings': 'sliders', '/admin': 'shield'}

# Set by the auth middleware for each request; read by `shell()` to render the user badge and filter nav.
_current_user = contextvars.ContextVar('dashboard_current_user', default=('', ''))  # (login, role)


def view(template, title, active='/', status_code=200, **context):
    """A full dashboard page from a page template (which extends base.html and fills `main`)."""
    return HTMLResponse(render(template, **shell(title, active), **context), status_code=status_code)


def shell(title, active):
    """What base.html needs: the title, the navigation for the user's role, the user badge, whether a call is live."""
    live = len(active_calls())
    try:
        waiting = sum(i['status'] == 'new' for i in issue_store.load()['issues'])
    except (OSError, ValueError):
        waiting = 0
    login, role = _current_user.get()
    nav = []
    for group, items in NAV:
        shown = [{'href': item[0], 'name': item[1], 'on': item[0] == active, 'icon': NAV_ICONS.get(item[0], 'doc'),
                  'count': waiting if item[0] == '/issues' else 0}
                 for item in items if len(item) == 2 or auth.role_allows(role, item[2])]
        if shown:
            nav.append({'name': group, 'links': shown})
    user = {'login': login, 'role': auth.ROLE_LABELS.get(role, role)} if login else None
    # The live panel is left off the full-page Live call view, which shows the same feed.
    waiting = len(call_queue.read_state()['waiting'])
    return {'title': title, 'nav': nav, 'user': user, 'call_live': live, 'call_waiting': waiting,
            'live_panel': active != '/live'}


def e(value):
    return escape('' if value is None else str(value))


def token_field():
    return f'<input type="hidden" name="token" value="{TOKEN}">'


# Call records are stamped with the server's local time (its TZ setting: Adelaide on the staff-testing
# server). The dashboard shows them in the display_timezone setting (Settings, Deployment), e.g. where
# the people reading it are; empty = the server's own zone, unchanged.
def _zone(name):
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


SERVER_ZONE = _zone(os.environ.get('TZ', ''))  # the zone the agent wrote its local times in
_shown_zone = {'mtime': object(), 'zone': None}


def shown_zone():
    """The display_timezone setting, re-read only when the private config changes."""
    try:
        mtime = configure.CONFIG.stat().st_mtime
    except OSError:
        mtime = None
    if _shown_zone['mtime'] != mtime:
        _shown_zone.update(mtime=mtime, zone=_zone(str(read_config().get('display_timezone') or '')))
    return _shown_zone['zone']


def to_shown(iso):
    """A stored time (naive = the server's local time, or with an offset) in the display zone, naive; None if unreadable."""
    try:
        moment = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    zone = shown_zone()
    if zone is None:
        return moment if moment.tzinfo is None else moment.astimezone().replace(tzinfo=None)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SERVER_ZONE) if SERVER_ZONE else moment.astimezone()
    return moment.astimezone(zone).replace(tzinfo=None)


def day_of(iso):
    """YYYY-MM-DD of a stored time, in the display zone."""
    moment = to_shown(iso)
    return moment.date().isoformat() if moment else str(iso or '')[:10]


def today_shown():
    zone = shown_zone()
    return datetime.now(zone).date() if zone else datetime.now().date()


def when_text(iso):
    moment = to_shown(iso) if iso else None
    return moment.strftime('%Y-%m-%d %H:%M') if moment else str(iso or '')[:16].replace('T', ' ')


# In templates: {{ token_field() }} and {{ x|when }} (Jinja escapes, so these return plain text or Markup).
TEMPLATES.globals['token_field'] = lambda: Markup(token_field())
TEMPLATES.filters['when'] = when_text
# In templates: {% if can('admin') %} hides what the signed-in role may not use (the routes check too).
# Roles, lowest first: viewer, admin, owner (auth.ROLES).
TEMPLATES.globals['can'] = lambda role: auth.role_allows(_current_user.get()[1], role)


def markdown(text):
    """Small renderer for our own documents: headings, lists, tables, code, bold, italics, links.

    Everything is escaped first; only http(s), relative and #anchor links are turned into links.
    """
    out, in_code, lst, table, para = [], False, None, [], []

    def inline(s):
        s = escape(s, quote=False)
        s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
        s = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', s)
        s = re.sub(r'(?<![\w*])\*([^*\s][^*]*?)\*(?![\w*])', r'<i>\1</i>', s)

        def link(m):
            href = m.group(2)
            if not re.match(r'(https?://|#|[\w./-]+$)', href) or href.startswith('//'):
                return m.group(1)
            if re.fullmatch(r'[\w.-]+\.(md|csv|pdf|html)', href):
                href = f'/docs/view/{href}'
            return f'<a href="{escape(href)}">{m.group(1)}</a>'
        return re.sub(r'\[([^\]]+)\]\(([^)\s]+)\)', link, s)

    def flush():
        nonlocal lst, table, para
        if para:
            out.append(f'<p>{inline(" ".join(para))}</p>'); para = []
        if lst:
            out.append(f'</{lst}>'); lst = None
        if table:
            rows = [[c.strip() for c in r.strip().strip('|').split('|')] for r in table
                    if not re.fullmatch(r'\|?[\s:|-]+\|?', r.strip())]
            head, body = rows[0], rows[1:]
            out.append('<table><tr>' + ''.join(f'<th>{inline(c)}</th>' for c in head) + '</tr>'
                       + ''.join('<tr>' + ''.join(f'<td>{inline(c)}</td>' for c in r) + '</tr>' for r in body) + '</table>')
            table = []
    for line in text.splitlines():
        if line.lstrip().startswith('```'):
            flush()
            out.append('</pre>' if in_code else '<pre>'); in_code = not in_code
            continue
        if in_code:
            out.append(escape(line)); continue
        stripped = line.strip()
        bullet = re.match(r'\s*[-*] (.*)', line)
        number = re.match(r'\s*\d+[.)] (.*)', line)
        if stripped.startswith('|'):
            if not table:
                flush()
            table.append(stripped); continue
        if table:
            flush()
        if bullet or number:
            kind = 'ul' if bullet else 'ol'
            if para or lst != kind:
                flush(); out.append(f'<{kind}>'); lst = kind
            out.append(f'<li>{inline((bullet or number).group(1))}</li>'); continue
        if lst and line.startswith('  ') and stripped:
            out[-1] = out[-1][:-5] + ' ' + inline(stripped) + '</li>'; continue
        if stripped.startswith('#'):
            flush()
            level = min(len(stripped) - len(stripped.lstrip('#')) + 1, 4)
            out.append(f'<h{level}>{inline(stripped.lstrip("#").strip())}</h{level}>')
        elif re.fullmatch(r'-{3,}|\*{3,}', stripped):
            flush(); out.append('<hr>')
        elif stripped:
            if lst:
                flush()
            para.append(stripped)
        else:
            flush()
    flush()
    if in_code:
        out.append('</pre>')
    return '\n'.join(out)


# ------------------------------------------------------------------ data

def pilot_status():
    try:
        with urlopen(PILOT_HEALTH, timeout=1.5) as response:
            return json.load(response)
    except Exception:
        return None


def read_config():
    return json.loads(configure.CONFIG.read_text(encoding='utf-8')) if configure.CONFIG.is_file() else {}


def calls():
    reviewed = review._load_state()
    rows = []
    for path in reversed(transcripts._calls()):
        try:
            info = transcripts.summary(path)
        except (OSError, ValueError):
            continue
        info['review'] = reviewed.get(path.name)
        rows.append(info)
    return rows


def harness_runs():
    runs = []
    if not harness.RUNS.is_dir():
        return runs
    for folder in sorted(harness.RUNS.iterdir(), reverse=True):
        results = folder / 'results.json'
        if not results.is_file():
            continue
        data = json.loads(results.read_text(encoding='utf-8'))
        firsts = [t['first_word_ms'] for r in data['results'] for t in r['run']['turns'] if t.get('first_word_ms') is not None]
        runs.append({'name': folder.name, 'data': data, 'passed': sum(r['passed'] for r in data['results']),
                     'total': len(data['results']), 'median': statistics.median(firsts) if firsts else None})
    return runs


def safe_child(folder, name, pattern):
    if not re.fullmatch(pattern, name or ''):
        raise HTTPException(404)
    path = (folder / name).resolve()
    if not path.is_relative_to(folder.resolve()) or not path.exists():
        raise HTTPException(404)
    return path


def call_url(file):
    """Page address for a saved call: the file name without .jsonl, so browsers treat it as a page."""
    return '/calls/' + escape(Path(file).stem)


def call_path(name):
    """Saved call file for a page address; the old .jsonl form still works."""
    stem = name[:-6] if name.endswith('.jsonl') else name
    return safe_child(transcripts.FOLDER, stem + '.jsonl', r'[\w-]+\.jsonl')


LIVE_SECONDS = 16 * 60  # a call lasts at most 15 minutes (app.CALL_SECONDS)


def _is_open(path):
    """True while a call file has been written to recently and has no `closed` record yet."""
    try:
        if datetime.now().timestamp() - path.stat().st_mtime > LIVE_SECONDS:
            return False
        with path.open('rb') as handle:
            handle.seek(max(0, path.stat().st_size - 4096))
            tail = handle.read().decode('utf-8', errors='replace')
    except OSError:
        return False
    return '"kind": "closed"' not in tail


def active_calls():
    """Call files of the calls in progress, newest first (the agent takes up to app.MAX_CALLS at once)."""
    return [p for p in reversed(transcripts._calls()[-30:]) if _is_open(p)]


def active_call():
    """The newest call in progress, or None."""
    live = active_calls()
    return live[0] if live else None


def usd(model_usage):
    """US$ at list prices (harness.PRICES) for a {model: token counts} map."""
    total = 0.0
    for model, u in (model_usage or {}).items():
        price = next((p for name, p in harness.PRICES.items() if str(model).startswith(name)), harness.PRICES['claude-opus-5-5'])
        total += (u.get('input', 0) * price[0] + u.get('output', 0) * price[1]
                  + u.get('cache_read', 0) * price[2] + u.get('cache_write', 0) * price[3]) / 1e6
    return total


def seconds_text(ms):
    return '–' if ms is None else f'{ms / 1000:.1f} s'


def duration_text(s):
    return '–' if s is None else f'{s // 60}:{s % 60:02d}'


def thousands(n):
    return f'{n / 1000:.1f}k' if n >= 1000 else str(n)


SLOW_MS = 2500  # first word later than this is marked slow


def transcript_parts(records):
    """A call's events as the conversation shows them (templates/_parts.html `transcript`):
    speech bubbles, tool cards with details, and per-reply timing and tokens."""
    out, pending = [], []
    for r in records:
        kind = r.get('kind')
        time = when_text(r.get('at'))[11:]
        if kind in ('greeting', 'agent', 'closing'):
            out.append({'kind': 'agent', 'greeting': kind == 'greeting', 'time': time, 'text': r['text']})
        elif kind in ('caller', 'reprompt'):
            out.append({'kind': kind, 'time': time, 'text': r['text']})
        elif kind == 'tool' and r.get('name') == 'report_problem':
            out.append({'kind': 'report', 'text': r.get('args', {}).get('description')})
        elif kind == 'tool':
            out.append({'kind': 'tool', 'summary': transcripts._tool_summary(r['name'], r.get('args', {}), r.get('result')),
                        'detail': json.dumps({'input': r.get('args', {}), 'result': r.get('result')}, indent=2,
                                             ensure_ascii=False, default=str)})
        elif kind == 'usage':
            pending.append(r)
        elif kind == 'turn':
            first = r.get('first_word_ms')
            usage = None
            if pending:
                by_model = {}
                for u in pending:
                    m = by_model.setdefault(u.get('model'), {})
                    for k in transcripts.USAGE_KEYS.values():
                        m[k] = m.get(k, 0) + u.get(k, 0)
                fresh = sum(u.get('input', 0) + u.get('cache_write', 0) for u in pending)
                cached = sum(u.get('cache_read', 0) for u in pending)
                tokens_out = sum(u.get('output', 0) for u in pending)
                usage = (f'{len(pending)} request{"s" if len(pending) != 1 else ""} · {thousands(fresh + cached)} tokens in '
                         f'({thousands(cached)} cached) · {thousands(tokens_out)} out · US${usd(by_model):.4f}')
                pending = []
            out.append({'kind': 'turn', 'slow': bool(first and first > SLOW_MS), 'first': seconds_text(first),
                        'reply': seconds_text(r.get('total_ms')), 'usage': usage})
        elif kind == 'silence':
            out.append({'kind': kind, 'seconds': r.get('seconds')})
        elif kind == 'echo_ignored':
            out.append({'kind': kind, 'text': r.get('text')})
        elif kind == 'interrupted':
            out.append({'kind': kind, 'text': r.get('heard')})
        elif kind == 'finish':
            out.append({'kind': kind, 'text': r.get('reason')})
        elif kind == 'suppressed':
            out.append({'kind': kind, 'reason': r.get('reason') or 'question already asked', 'text': r.get('text')})
        elif kind == 'error':
            out.append({'kind': kind, 'text': r.get('text')})
        elif kind == 'closed':
            out.append({'kind': kind, 'text': r.get('reason') or 'caller hung up'})
        elif kind == 'transfer':  # the support line's outcome, after the AI's part of the call
            out.append({'kind': kind, 'text': transcripts.format_event(r).split('│', 1)[-1].strip()})
    return out


def call_stats(info):
    """A call's figure tiles and per-reply bars (templates/_parts.html `stats`)."""
    s = transcripts.stats(info['records'])
    cost = usd(s['by_model']) if s['tokens'] else None
    t = s['tokens']
    ticket = (f"#{s['ticket']['number']}{' (dry run)' if s['ticket']['dry_run'] else ''}" if s['ticket'] else 'none')
    cards = [
        (duration_text(s['duration_s']), 'Duration' + (' so far' if s['open'] else ''), f"{s['caller_turns']} caller turns · {s['replies']} replies"),
        (seconds_text(s['first_word_avg_ms']), 'Avg time to first word', f"slowest {seconds_text(s['first_word_max_ms'])}"),
        (seconds_text(s['turn_avg_ms']), 'Avg full reply', f"{s['interruptions']} interruption{'s' if s['interruptions'] != 1 else ''}"),
        (str(s['tool_calls']), 'Tool calls', ', '.join(s['tools']) or 'none'),
        (ticket, 'Ticket', ''),
        (thousands(t['input'] + t['cache_read'] + t['cache_write']) if t else '–', 'Tokens in',
         f"{thousands(t['cache_read'])} from cache · {s['requests']} requests" if t else 'not recorded for this call'),
        (thousands(t['output']) if t else '–', 'Tokens out', ''),
        (f'US${cost:.3f}' if cost is not None else '–', 'Model cost', 'list price, AI only (not Twilio/voice)' if t else 'recorded from this version on'),
    ]
    bars = []
    if s['first_words_ms']:
        top = max(max(s['first_words_ms']), SLOW_MS)
        bars = [{'n': i, 'ms': ms, 'slow': ms > SLOW_MS, 'height': max(3, round(ms / top * 100))}
                for i, ms in enumerate(s['first_words_ms'], 1)]
    return {'tiles': cards, 'bars': bars, 'slow_s': f'{SLOW_MS / 1000:.1f}'}


# ------------------------------------------------------------------ background jobs (tests, reviews)

async def run_job(job_id, command):
    job = JOBS[job_id]
    process = await asyncio.create_subprocess_exec(*command, cwd=str(HERE), stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.STDOUT,
                                                   env={**os.environ, 'PYTHONUTF8': '1'})
    async for raw in process.stdout:
        line = raw.decode('utf-8', errors='replace').rstrip()
        if line and not line.startswith('[pilot] turn'):
            job['lines'].append(line)
    job['code'] = await process.wait()
    job['done'] = True


def start_job(title, command):
    if any(not j['done'] for j in JOBS.values()):
        raise HTTPException(409, 'Another test or review is still running; wait for it to finish.')
    job_id = datetime.now().strftime('%H%M%S') + secrets.token_hex(2)
    JOBS[job_id] = {'title': title, 'command': command, 'started': datetime.now().isoformat(timespec='seconds'),
                    'lines': [], 'done': False, 'code': None}
    asyncio.get_running_loop().create_task(run_job(job_id, command))
    return job_id


# ------------------------------------------------------------------ pages

# ------------------------------------------------------------------ trends

TREND_DAYS = (14, 30, 90)


def trends(rows, runs, days, today=None):
    """Per-day figures for the last `days` days: calls, average first word, AI cost per call; and test pass rates."""
    from datetime import date, timedelta
    today = today or today_shown()
    span = [today - timedelta(days=n) for n in range(days - 1, -1, -1)]
    per_day = {d.isoformat(): {'calls': 0, 'firsts': [], 'costs': []} for d in span}
    for r in rows:
        day = per_day.get(day_of(r['at']))
        if day is None:
            continue
        s = transcripts.stats(r['records'])
        day['calls'] += 1
        day['firsts'] += s['first_words_ms']
        if s['tokens']:
            day['costs'].append(usd(s['by_model']))
    out = []
    for d in span:
        v = per_day[d.isoformat()]
        out.append({'day': d, 'calls': v['calls'],
                    'first_ms': round(sum(v['firsts']) / len(v['firsts'])) if v['firsts'] else None,
                    'cost': sum(v['costs']) / len(v['costs']) if v['costs'] else None, 'costed': len(v['costs'])})
    first = span[0].isoformat()
    tests = [{'name': r['name'], 'when': r['data']['settings'].get('started', ''), 'passed': r['passed'], 'total': r['total'],
              'rate': r['passed'] / r['total'] if r['total'] else None}
             for r in reversed(runs) if r['data']['settings'].get('started', '')[:10] >= first]
    return out, tests


def day_label(d):
    return f'{d.day} {d.strftime("%b")}'


def spark_data(points, kind, fmt, reference=None, reference_label='', ceiling=None):
    """Geometry for a small single-series SVG chart (the `spark` macro in templates/pages/overview.html).
    points: [(label, value or None, tooltip)]. kind: 'bar', 'line' or 'dots'. ceiling fixes the top of
    the scale (e.g. 100 for percentages). None when there is nothing to draw."""
    w, h, left, right, top, bottom = 320, 132, 36, 6, 10, 108
    values = [v for _, v, _ in points if v is not None]
    if not values:
        return None
    top_value = max(values + ([reference] if reference is not None else []))
    top_value = ceiling or (top_value * 1.15 if top_value > 0 else 1)
    n = len(points)
    step = (w - left - right) / max(n, 1)
    x = lambda i: left + step * i + step / 2
    y = lambda v: bottom - (bottom - top) * (v / top_value)
    chart = {'w': w, 'h': h, 'left': left, 'right': right, 'top': top, 'bottom': bottom, 'top_label': fmt(top_value),
             'reference': None, 'bars': [], 'lines': [], 'dots': [], 'step': f'{step:.1f}',
             'x0': f'{x(0):.1f}', 'xn': f'{x(n - 1):.1f}', 'first_label': points[0][0], 'last_label': points[-1][0],
             # hover targets: the whole column, wider than the mark
             'hits': [{'x': f'{left + step * i:.1f}', 'tip': tip} for i, (_, _, tip) in enumerate(points)]}
    if reference is not None:
        chart['reference'] = {'y': f'{y(reference):.1f}', 'label_y': f'{y(reference) - 4:.1f}', 'label': reference_label}
    if kind == 'bar':
        width = min(step - 2, 16)
        for i, (_, v, _) in enumerate(points):
            if v:
                top_y = y(v)
                chart['bars'].append({'x': f'{x(i) - width / 2:.1f}', 'y': f'{top_y:.1f}', 'width': f'{width:.1f}',
                                      'height': f'{bottom - top_y:.1f}'})
    else:
        if kind == 'line':
            segment = []
            for i, (_, v, _) in enumerate(points + [(None, None, None)]):
                if v is None:
                    if len(segment) > 1:
                        chart['lines'].append(' '.join(segment))
                    segment = []
                else:
                    segment.append(f'{x(i):.1f},{y(v):.1f}')
        chart['dots'] = [{'cx': f'{x(i):.1f}', 'cy': f'{y(v):.1f}'} for i, (_, v, _) in enumerate(points) if v is not None]
    return chart


def trend_charts(rows, runs, days):
    """The Overview's trend cards (title, headline value, note, chart) and its daily figures."""
    data, tests = trends(rows, runs, days)
    calls_total = sum(d['calls'] for d in data)
    all_firsts = [d['first_ms'] for d in data if d['first_ms'] is not None]
    costed = [(d['cost'], d['costed']) for d in data if d['cost'] is not None]
    avg_cost = sum(c * n for c, n in costed) / sum(n for _, n in costed) if costed else None
    rates = [t['rate'] for t in tests if t['rate'] is not None]
    charts = [
        ('Calls per day', f'{calls_total}', f'calls in {days} days',
         spark_data([(day_label(d['day']), d['calls'], f"{day_label(d['day'])}: {d['calls']} call{'s' if d['calls'] != 1 else ''}") for d in data],
               'bar', lambda v: f'{v:.0f}')),
        ('Average time to first word', seconds_text(round(sum(all_firsts) / len(all_firsts))) if all_firsts else '–',
         f'average of daily averages · dashed line = {SLOW_MS / 1000:.1f} s',
         spark_data([(day_label(d['day']), d['first_ms'], f"{day_label(d['day'])}: " + (seconds_text(d['first_ms']) if d['first_ms'] else 'no calls'))
                for d in data], 'line', lambda v: f'{v / 1000:.1f} s', SLOW_MS, f'{SLOW_MS / 1000:.1f} s')),
        ('AI cost per call', f'US${avg_cost:.3f}' if avg_cost is not None else '–',
         'list price, AI only · recorded from the token-usage version on',
         spark_data([(day_label(d['day']), d['cost'], f"{day_label(d['day'])}: " + (f"US${d['cost']:.3f} per call ({d['costed']} costed)" if d['cost'] is not None else 'no costed calls'))
                for d in data], 'line', lambda v: f'${v:.2f}')),
        ('Test pass rate', f'{rates[-1] * 100:.0f}%' if rates else '–', 'latest run · each dot is one run (scenario sets can differ)',
         spark_data([(t['when'][5:10].replace('-', '/'), t['rate'] * 100 if t['rate'] is not None else None,
                 f"{t['when']}: {t['passed']}/{t['total']} passed") for t in tests] or [('', None, '')],
               'dots', lambda v: f'{v:.0f}%', ceiling=100)),
    ]
    cards = [{'title': title, 'value': value, 'note': note, 'chart': chart} for title, value, note, chart in charts]
    daily = [{'day': day_label(d['day']), 'calls': d['calls'], 'first': seconds_text(d['first_ms']), 'cost': d['cost']}
             for d in reversed(data) if d['calls']]
    return cards, daily


@app.get('/')
async def overview(days: int = 14):
    days = days if days in TREND_DAYS else 14
    status = await asyncio.to_thread(pilot_status)
    cfg = read_config()
    rows = calls()
    today = today_shown().isoformat()
    reports = pilot_log.read_reports()
    runs = harness_runs()
    unreviewed = sum(1 for r in rows if r['review'] is None and r['turns'])
    issue_store.sync()
    tracked = issue_store.load()['issues']
    new_issues = sum(i['status'] == 'new' for i in tracked)
    open_issues = sum(i['status'] == 'open' for i in tracked)
    options = None
    try:
        import claude_reply
        options = claude_reply.request_options(cfg) if cfg.get('provider') == 'anthropic' else None
    except ValueError:
        pass
    charts, daily = trend_charts(rows, runs, days)
    try:
        public = configure.public_base(cfg)
    except ValueError:
        public = 'not a valid address (check VOICE_PUBLIC_URL)'
    from_env = bool(os.environ.get(configure.PUBLIC_URL_ENV, '').strip())
    return view('pages/overview.html', 'Overview', '/', status=status, options=options, cfg=cfg,
                public=public, public_from_env=from_env, release=pilot_log.CODE_RELEASE, code=pilot_log.CODE_VERSION,
                live=len(active_calls()), busy=busy_counts(), queued=queue_counts(), max_calls=voice_app.max_calls(cfg), today_calls=sum(1 for r in rows if day_of(r['at']) == today),
                saved=len(rows), reports=len(reports), new_issues=new_issues, open_issues=open_issues,
                unreviewed=unreviewed, last=runs[0] if runs else None, trend_days=TREND_DAYS, days=days,
                charts=charts, daily=daily, latest=calls_rows(rows[:8]) if rows else [], headers=call_headers())


def with_stats(rows):
    """Adds each call's figures (and AI cost, when recorded) to its row, once."""
    for r in rows:
        if 'stats' not in r:
            r['stats'] = transcripts.stats(r['records'])
            r['cost'] = usd(r['stats']['by_model']) if r['stats']['tokens'] else None
    return rows


CALL_COLUMNS = [(None, 'Name'), ('when', 'When'), (None, 'Ref'), (None, 'Caller'), ('length', 'Length'), ('turns', 'Turns'),
                 ('first', 'Avg first word'), (None, 'Ticket'), ('cost', 'AI cost'), (None, 'Ended'), (None, 'Status'), (None, 'Version')]


def calls_rows(rows):
    """The calls table's rows (templates/_parts.html `calls_table`)."""
    out, live = [], {p.name for p in active_calls()}
    for r in with_stats(rows):
        s = r['stats']
        moment = to_shown(r['at'])
        out.append({'url': call_url(r['file']), 'at': r['at'], 'reference': r['reference'], 'caller': r['caller'],
                    'name': r.get('name', ''), 'day': day_of(r['at']),
                    'day_label': f"{moment:%A} {moment.day} {moment:%B}" if moment else '',
                    'duration': duration_text(s['duration_s']), 'turns': r['turns'],
                    'slow': bool(s['first_word_avg_ms'] and s['first_word_avg_ms'] > SLOW_MS),
                    'first': seconds_text(s['first_word_avg_ms']), 'ticket': s['ticket']['number'] if s['ticket'] else None,
                    'cost': r['cost'], 'live': r['file'] in live, 'ended': r['ended'], 'info': r,
                    'version': (r['version'] or {}).get('code', '')})
    return out


def call_headers(sort_link=None):
    """Column headings for the calls table; sort_link(key, label) gives a heading's link and arrow."""
    return [{'label': label, **(sort_link(key, label) if sort_link and key else {'href': None, 'arrow': ''})}
            for key, label in CALL_COLUMNS]


CALL_FILTERS = ('q', 'range', 'start', 'end', 'show', 'ticket', 'speed', 'ended', 'version', 'sort', 'dir')
SHOW = [('all', 'All calls'), ('attention', 'Needs attention'), ('unreviewed', 'Not reviewed'), ('reported', 'Problem reported'),
        ('issues', 'Has open issues')]
RANGES = [('', 'Any time'), ('today', 'Today'), ('7', 'Last 7 days'), ('30', 'Last 30 days')]
SORTS = {'when': lambda r: r['at'], 'length': lambda r: r['stats']['duration_s'] or 0, 'turns': lambda r: r['turns'],
         'first': lambda r: r['stats']['first_word_avg_ms'] or 0, 'cost': lambda r: r['cost'] or 0}
PAGE_SIZE = 25


def filter_calls(rows, f):
    """Applies the Calls page filters (a dict of query values) and sort; returns the matching rows."""
    from datetime import date, timedelta
    rows = with_stats(rows)
    q = f.get('q', '').strip().lower()
    if q:
        def said(r):
            return any(q in str(x.get('text', '')).lower() for x in r['records'] if x.get('kind') in ('caller', 'agent', 'greeting', 'closing'))
        rows = [r for r in rows if q in (r['reference'], r['caller']) or q == r['file'][:8] or said(r)]
    start, end = f.get('start', ''), f.get('end', '')
    if f.get('range') == 'today':
        start = end = today_shown().isoformat()
    elif f.get('range') in ('7', '30'):
        start, end = (today_shown() - timedelta(days=int(f['range']) - 1)).isoformat(), ''
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', start or ''):
        rows = [r for r in rows if day_of(r['at']) >= start]
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', end or ''):
        rows = [r for r in rows if day_of(r['at']) <= end]
    show = f.get('show', 'all')
    if show == 'attention':
        rows = [r for r in rows if r['flagged'] or (r['review'] and r['review']['issues'])]
    elif show == 'unreviewed':
        rows = [r for r in rows if r['review'] is None]
    elif show == 'reported':
        rows = [r for r in rows if r['flagged']]
    elif show == 'issues':
        open_calls = {i.get('call_file') for i in issue_store.load()['issues'] if i['status'] in issue_store.ACTIVE}
        rows = [r for r in rows if r['file'] in open_calls]
    if f.get('ticket') in ('yes', 'no'):
        rows = [r for r in rows if bool(r['stats']['ticket']) == (f['ticket'] == 'yes')]
    if f.get('speed') == 'slow':
        rows = [r for r in rows if (r['stats']['first_word_avg_ms'] or 0) > SLOW_MS]
    if f.get('ended'):
        rows = [r for r in rows if (r['ended'] or 'hung up') == f['ended']]
    if f.get('version'):
        rows = [r for r in rows if (r['version'] or {}).get('code') == f['version']]
    key = SORTS.get(f.get('sort'), SORTS['when'])
    return sorted(rows, key=key, reverse=f.get('dir', 'desc') != 'asc')


@app.get('/calls')
async def calls_page(request: Request, page_number: int = Query(1, alias='page')):
    f = {k: request.query_params.get(k, '') for k in CALL_FILTERS}
    everything = calls()
    rows = filter_calls(everything, f)
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    page_number = min(max(1, page_number), pages)
    shown = rows[(page_number - 1) * PAGE_SIZE: page_number * PAGE_SIZE]
    # Calls newest (or oldest) first are grouped by day, each group shown or hidden (static/calls.js).
    grouped = (f.get('sort') or 'when') == 'when'
    days = {}
    for r in rows:
        d = days.setdefault(day_of(r['at']), {'calls': 0, 'tickets': 0})
        d['calls'] += 1
        d['tickets'] += bool(r['stats']['ticket'])

    def link(**changes):
        values = {**{k: v for k, v in f.items() if v}, **changes}
        return '/calls?' + urlencode({k: v for k, v in values.items() if v not in ('', None)})

    def sort_link(key, label):
        current = (f.get('sort') or 'when') == key
        direction = 'asc' if current and f.get('dir', 'desc') != 'asc' else 'desc'
        arrow = (' ▲' if f.get('dir') == 'asc' else ' ▼') if current else ''
        return {'href': link(sort=key, dir=direction, page=''), 'arrow': arrow}
    versions = sorted({(r['version'] or {}).get('code', '') for r in everything} - {''}, reverse=True)
    endings = sorted({r['ended'] or 'hung up' for r in everything})
    s_list = [r['stats'] for r in rows]
    firsts = [s['first_word_avg_ms'] for s in s_list if s['first_word_avg_ms'] is not None]
    costs = [r['cost'] for r in rows if r['cost'] is not None]
    summary = {'shown': len(rows), 'total': len(everything), 'minutes': sum(s['duration_s'] or 0 for s in s_list) // 60,
               'first': seconds_text(round(sum(firsts) / len(firsts))) if firsts else '–',
               'tickets': sum(1 for s in s_list if s['ticket']), 'cost': sum(costs), 'costed': len(costs)}
    ranges = [{'text': t, 'href': link(range=v, start='', end='', page=''),
               'on': f.get('range', '') == v and not f.get('start') and not f.get('end')} for v, t in RANGES]
    return view('pages/calls.html', 'Calls', '/calls', f=f, ranges=ranges, summary=summary,
                csv_href='/calls.csv' + link(page='')[len('/calls'):], export_href='/calls/export.zip' + link(page='')[len('/calls'):],
                show_options=SHOW, slow_s=f'{SLOW_MS / 1000:.1f}',
                endings=[(x, x) for x in endings], versions=[(x, x) for x in versions],
                active_filters=any(f.get(k) for k in CALL_FILTERS if k not in ('sort', 'dir')),
                rows=calls_rows(shown) if shown else [], headers=call_headers(sort_link), grouped=grouped, days=days,
                pages=pages, page_number=page_number,
                newer=link(page=page_number - 1) if page_number > 1 else None,
                older=link(page=page_number + 1) if page_number < pages else None)


def calls_csv_text(rows):
    """The calls as CSV: one row per call (the Calls page's download, and part of the review export)."""
    import csv
    import io
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['started', 'name', 'reference', 'caller_digits', 'length_s', 'caller_turns', 'avg_first_word_ms', 'max_first_word_ms',
                     'ticket', 'ai_cost_usd', 'tokens_in', 'tokens_out', 'ended', 'reported', 'review_issues', 'version'])
    for r in rows:
        s, t = r['stats'], r['stats']['tokens'] or {}
        writer.writerow([when_text(r['at']), r.get('name', ''), r['reference'], r['caller'], s['duration_s'], r['turns'], s['first_word_avg_ms'], s['first_word_max_ms'],
                         (s['ticket'] or {}).get('number', ''), '' if r['cost'] is None else f"{r['cost']:.4f}",
                         t.get('input', 0) + t.get('cache_read', 0) + t.get('cache_write', 0) if t else '', t.get('output', '') if t else '',
                         r['ended'] or 'hung up', 'yes' if r['flagged'] else '', len(r['review']['issues']) if r['review'] else '',
                         (r['version'] or {}).get('code', '')])
    return out.getvalue()


@app.get('/calls.csv')
async def calls_csv(request: Request):
    f = {k: request.query_params.get(k, '') for k in CALL_FILTERS}
    return PlainTextResponse(calls_csv_text(filter_calls(calls(), f)), media_type='text/csv; charset=utf-8',
                             headers={'Content-Disposition': f'attachment; filename="calls-{datetime.now():%Y%m%d}.csv"'})


def readable_call(path):
    """One saved call as text, the way transcripts.py --find prints it (who said what, tools, timings)."""
    lines = []
    for line in path.read_text(encoding='utf-8').splitlines():
        with suppress(ValueError):
            text = transcripts.format_event(json.loads(line)) if line.strip() else None
            if text:
                lines.append(text)
    return '\n'.join(lines) + '\n'


@app.get('/calls/export.zip', dependencies=[auth.requires('owner')])
async def calls_export(request: Request):
    """Everything needed to review the calls the Calls page shows (same filters), as one zip, so the
    development team can review production's calls without access to the server (10 Dec 2026)."""
    import io
    import zipfile
    f = {k: request.query_params.get(k, '') for k in CALL_FILTERS}
    rows = filter_calls(calls(), f)
    stamp = datetime.now()
    first_day = min((r['at'][:10] for r in rows), default='')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as z:
        for r in rows:
            path = transcripts.FOLDER / r['file']
            with suppress(OSError):
                z.writestr(f'calls/{path.stem}.txt', readable_call(path))
                z.writestr(f'raw/{path.name}', path.read_text(encoding='utf-8'))
        z.writestr('calls.csv', calls_csv_text(rows))
        reports = sorted(review.FOLDER.glob('*.md')) if review.FOLDER.is_dir() else []
        for report in reports:  # the automatic review reports from the first exported call's day on
            if not first_day or report.stem[:8] >= first_day.replace('-', ''):
                with suppress(OSError):
                    z.writestr(f'reviews/{report.name}', report.read_text(encoding='utf-8'))
        for path, name in ((issue_store.STORE, 'issues.json'), (pilot_log.FEEDBACK_LOG, 'reports.jsonl')):
            with suppress(OSError):
                z.writestr(name, path.read_text(encoding='utf-8'))
        shown = {k: v for k, v in f.items() if v}
        z.writestr('README.txt', '\n'.join([
            f'LSPvoice call export, {stamp:%Y-%m-%d %H:%M} (server time), by {request.state.login}.',
            f'Calls: {len(rows)}' + (f' (filters: {shown})' if shown else ' (all saved calls)') + '.',
            f'Dashboard version: {pilot_log.CODE_VERSION}.', '',
            'calls/      each call as text: who said what, tool calls and results, interruptions, timings',
            'raw/        each call\'s transcript file, unchanged',
            'calls.csv   one row per call',
            'reviews/    automatic review reports from the first exported call\'s day on',
            'issues.json the issues list; reports.jsonl the problems testers reported by voice', '',
            'Private: contains callers\' names, phone numbers and what they said. Keep it out of shared places.', '']))
    auth.audit('calls_exported', login=request.state.login, ip=auth.client_ip(request), calls=len(rows), filters=shown)
    return Response(buffer.getvalue(), media_type='application/zip',
                    headers={'Content-Disposition': f'attachment; filename="lspvoice-calls-{stamp:%Y%m%d-%H%M}.zip"'})


@app.get('/calls/{name}/raw')
async def call_raw(name: str):
    path = call_path(name)
    return PlainTextResponse(path.read_text(encoding='utf-8'), media_type='text/plain; charset=utf-8')


@app.get('/calls/{name}')
async def call_detail(name: str, made: str = ''):
    path = call_path(name)
    if name.endswith('.jsonl'):
        return RedirectResponse(call_url(path.name) + (f'?made={made}' if made else ''), status_code=307)
    info = transcripts.summary(path)
    reviewed = review._load_state().get(path.name)
    v = info['version'] or {}
    files = [p.name for p in transcripts._calls()]
    index = files.index(path.name)
    newer = files[index + 1] if index + 1 < len(files) else None
    older = files[index - 1] if index > 0 else None
    live = path in active_calls()
    issue_store.sync()
    linked = [i for i in issue_store.load()['issues'] if i.get('call_file') == path.name]
    return view('pages/call.html', f'Call {info["reference"] or ""}', '/calls', info=info, v=v, reviewed=reviewed,
                status={**info, 'review': reviewed}, made=made, url=call_url(path.name), live=live, linked=linked,
                newer=call_url(newer) if newer else None, older=call_url(older) if older else None,
                figures=call_stats(info), conversation=transcript_parts(info['records']), editing=EDITING)


@app.post('/calls/{name}/scenario', dependencies=[auth.requires('admin')])
async def call_to_scenario(name: str, token: str = Form('')):
    check_token(token)
    require_editing()
    path = call_path(name)
    info = transcripts.summary(path)
    key = info['reference'] or info['caller']
    if not key:
        raise HTTPException(400, 'This call has no reference or caller digits to look it up by.')
    try:
        scenario = harness.scenario_from_call(key)
        harness.add_scenario(scenario)
    except SystemExit as stop:
        raise HTTPException(409, str(stop))
    return RedirectResponse(f'{call_url(path.name)}?made={scenario["id"]}', status_code=303)


@app.post('/calls/{name}/review', dependencies=[auth.requires('admin')])
async def call_review(name: str, token: str = Form('')):
    check_token(token)
    path = call_path(name)
    info = transcripts.summary(path)
    key = info['reference'] or info['caller']
    command = [sys.executable, 'review.py', '--budget', '0.05'] + (['--again', key] if key else [])
    return RedirectResponse(f'/jobs/{start_job(f"Review call {key or path.name}", command)}', status_code=303)


@app.get('/reports')
async def reports_page():
    reports = list(reversed(pilot_log.read_reports()))
    files = {}
    for path in transcripts._calls():
        m = re.search(r'-ref(\d{4})-', path.name)
        if m:
            files[m.group(1)] = path.name
    shown = [{**r, 'file': call_url(files[r['reference']]) if r['reference'] in files else None} for r in reports]
    return view('pages/reports.html', 'Reports', '/reports', reports=shown)


REVIEW_TABS = [('attention', 'Needs attention'), ('pending', 'Not reviewed'), ('all', 'All calls')]


def review_rows():
    """One row per saved call with its review result: findings split into criterion and reason."""
    live = {p.name for p in active_calls()}
    rows = []
    for info in calls():
        result = info['review']
        findings = []
        for issue in (result or {}).get('issues', []):
            criterion, _, reason = issue.partition(': ')
            findings.append({'criterion': criterion, 'reason': reason})
        rows.append({'file': info['file'], 'at': info['at'], 'reference': info['reference'], 'caller': info['caller'],
                     'turns': info['turns'], 'url': call_url(info['file']), 'reports': info['reports'],
                     'flagged': info['flagged'] or bool(result and result.get('flagged')), 'review': result,
                     'findings': findings, 'live': info['file'] in live})
    for r in rows:
        r['pending'] = r['review'] is None and not r['live']
        r['attention'] = r['flagged'] or bool(r['findings'])
    return rows


@app.get('/reviews')
async def reviews_page(show: str = '', file: str = ''):
    folder = review.FOLDER
    reports = sorted(folder.glob('2*.md'), reverse=True) if folder.is_dir() else []
    if file:  # one review report, as written by review.py
        chosen = safe_child(folder, file, r'\d{8}-\d{6}\.md')
        return view('pages/reviews.html', 'Reviews', '/reviews', report=Markup(markdown(chosen.read_text(encoding='utf-8'))),
                    report_name=chosen.stem, reports=reports)
    rows = review_rows()
    counts = {'attention': sum(r['attention'] for r in rows), 'pending': sum(r['pending'] for r in rows), 'all': len(rows)}
    if show not in counts:
        show = 'attention' if counts['attention'] else 'all'
    shown = [r for r in rows if show == 'all' or r[show]]
    reviewed = [r['review']['reviewed'] for r in rows if r['review'] and r['review'].get('reviewed')]
    tabs = [{'key': key, 'label': label, 'count': counts[key], 'on': key == show, 'href': f'/reviews?show={key}'}
            for key, label in REVIEW_TABS]
    return view('pages/reviews.html', 'Reviews', '/reviews', rows=shown[:300], more=max(0, len(shown) - 300), tabs=tabs,
                show=show, counts=counts, reviewed=sum(r['review'] is not None for r in rows),
                last_run=max(reviewed) if reviewed else None, reports=reports)


@app.post('/reviews/run', dependencies=[auth.requires('owner')])
async def reviews_run(request: Request, token: str = Form('')):
    check_token(token)
    auth.audit('review_run', login=request.state.login, ip=auth.client_ip(request))
    return RedirectResponse(f'/jobs/{start_job("Review new calls", [sys.executable, "review.py", "--budget", "0.20"])}', status_code=303)


@app.get('/tests')
async def tests_page():
    runs = harness_runs()
    scenarios = json.loads(harness.SCENARIOS.read_text(encoding='utf-8'))['scenarios']
    tags = sorted({t for s in scenarios for t in s.get('tags', [])})
    return view('pages/tests.html', 'Tests', '/tests', runs=runs, scenarios=scenarios, tags=tags)


CHANGE_PILL = {'broke': ('bad', '▼ broke'), 'fixed': ('ok', '▲ fixed'), 'still failing': ('warn', 'still failing'),
               'still passing': ('grey', 'still passing'), 'only after': ('info', 'new in after'), 'only before': ('grey', 'not in after')}


def load_run(name):
    folder = safe_child(harness.RUNS, name, r'\d{8}-\d{6}')
    results = folder / 'results.json'
    if not results.is_file():
        raise HTTPException(404)
    return json.loads(results.read_text(encoding='utf-8'))


def delta_data(before, after, unit, digits=1, lower_is_better=True, scale=1.0):
    """A change between two figures, for the `delta` macro in templates/pages/compare.html."""
    if before is None or after is None:
        return None
    diff = (after - before) * scale
    if round(diff, digits + 1) == 0:
        return {'zero': True}
    good = (diff < 0) == lower_is_better
    return {'zero': False, 'good': good, 'text': f'{"+" if diff > 0 else "−"}{abs(diff):.{digits}f}{unit}'}


@app.get('/tests/compare')
async def tests_compare(a: str = '', b: str = ''):
    runs = harness_runs()
    if len(runs) < 2 and not (a and b):
        return view('pages/compare.html', 'Compare runs', '/tests', empty=True)
    a, b = a or runs[1]['name'], b or runs[0]['name']
    if a == b:
        raise HTTPException(400, 'Pick two different runs.')
    da, db = load_run(a), load_run(b)
    c = harness.compare_runs(da, db)
    ta, tb = c['a'], c['b']
    warnings = []
    if ta['skipped'] or tb['skipped']:
        warnings.append('A run stopped at its budget, so some scenarios were not run in it.')
    if c['counts']['only before'] or c['counts']['only after']:
        warnings.append('The runs did not cover the same scenarios; only shared scenarios are compared fairly.')
    rows = []
    for r in c['rows']:
        sa, sb = r['a'], r['b']
        pill_class, label = CHANGE_PILL[r['change']]
        rows.append({**r, 'pill': pill_class, 'label': label,
                     'why': bool((sb and sb['reasons']) or (sa and sa['reasons'] and r['change'] == 'fixed')),
                     'first_delta': delta_data(sa['first_ms'], sb['first_ms'], ' s', 1, scale=0.001) if sa and sb else None,
                     'cost_delta': delta_data(sa['cost'], sb['cost'], '', 4) if sa and sb else None})
    rerun = [r['id'] for r in c['rows'] if r['change'] in ('broke', 'still failing') and re.fullmatch(r'[A-Za-z0-9-]+', r['id'])]
    return view('pages/compare.html', 'Compare runs', '/tests', empty=False, runs=runs, a=a, b=b, c=c, rows=rows,
                warnings=warnings, rerun=rerun, first_delta=delta_data(ta['first_ms'], tb['first_ms'], ' s', 2, scale=0.001))


@app.post('/tests/run', dependencies=[auth.requires('owner')])
async def tests_run(request: Request, token: str = Form(''), selection: str = Form('all'), only: str = Form(''),
                    repeat: str = Form('1'), thinking: str = Form(''), budget: str = Form('0.50')):
    check_token(token)
    command = [sys.executable, 'harness.py', '--budget', str(min(float(budget), 1.0)), '--repeat', str(max(1, min(int(repeat), 3)))]
    if only.strip():
        if not re.fullmatch(r'[A-Za-z0-9,\- ]+', only):
            raise HTTPException(400, 'Scenario IDs: letters, digits, dashes and commas only.')
        command += ['--only', only.replace(' ', '')]
    elif selection.startswith('tag:'):
        command += ['--tag', selection[4:]]
    if thinking in ('between_tools', 'adaptive'):
        command += ['--set', f'thinking={thinking}']
    auth.audit('harness_run', login=request.state.login, ip=auth.client_ip(request),
               selection=selection, only=only, repeat=repeat, budget=budget, thinking=thinking)
    return RedirectResponse(f'/jobs/{start_job("Conversation tests", command)}', status_code=303)


@app.get('/tests/{name}')
async def test_run(name: str):
    folder = safe_child(harness.RUNS, name, r'\d{8}-\d{6}')
    data = json.loads((folder / 'results.json').read_text(encoding='utf-8'))
    results = [{**r, 'transcript': harness.render_transcript({**r['run'], 'transcript': [tuple(t) for t in r['run']['transcript']]})}
               for r in data['results']]
    names = [r['name'] for r in harness_runs()]
    previous = names[names.index(name) + 1] if name in names and names.index(name) + 1 < len(names) else None
    return view('pages/test_run.html', 'Test run', '/tests', s=data['settings'], name=name, previous=previous,
                results=results, passed=sum(r['passed'] for r in data['results']), cost=data['cost'],
                skipped=data.get('skipped'))


@app.get('/jobs/{job_id}')
async def job_page(job_id: str):
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404)
    return view('pages/job.html', job['title'], '/tests' if 'test' in job['title'].lower() else '/reviews',
                job=job, job_id=job_id)


@app.get('/jobs/{job_id}/status')
async def job_status(job_id: str):
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404)
    link = None
    if job['done']:
        text = '\n'.join(job['lines'])
        m = re.search(r'harness[\\/](\d{8}-\d{6})[\\/]report\.md', text)
        r = re.search(r'reviews[\\/](\d{8}-\d{6}\.md)', text)
        link = f'/tests/{m.group(1)}' if m else (f'/reviews?file={r.group(1)}' if r else None)
    return JSONResponse({'lines': job['lines'][-400:], 'done': job['done'], 'code': job['code'], 'link': link})


SETTINGS_LOG = private_path('settings-log.jsonl')
# key -> (group, label, what it does, default as shown)
SETTING_INFO = {
    'anthropic_model': ('AI model', 'Model', 'Claude model that writes every reply.', 'claude-sonnet-5-5'),
    'effort': ('AI model', 'Effort', 'How hard the model works on each reply. Higher is slower and costs more.', 'low'),
    'thinking': ('AI model', 'Thinking', 'between_tools = no thinking before speaking (fastest); adaptive = may think first (slower).',
                 'between_tools where the model allows it'),
    'display_timezone': ('Deployment', 'Time zone shown', 'The dashboard shows call times in this time zone, for example '
                         'Australia/Brisbane or Australia/Sydney. Empty = the server\'s time zone.', ''),
    'served_hospitals': ('Deployment', 'Hospitals served', 'Hospital codes from the inventory, comma-separated (RNS, RAH), '
                         'or all. Callers at any other hospital are told straight away; with one hospital it is '
                         'recorded on tickets without asking.', 'RNS'),
    'terminal': ('Deployment', 'Bedside screen model', 'lspc15mf = every screen is the 15.6-inch LSPC15mf, so the '
                 'assistant does not ask which screen; ask = it works the screen out from what the caller describes.',
                 'lspc15mf'),
    'flows': ('Conversation and tickets', 'Ticket flow', 'on = tickets only through the code-enforced ticket flow; off = direct ticket tool.', 'on'),
    'tickets': ('Conversation and tickets', 'Tickets', 'live = real Zoho Desk tickets; dry_run = saved locally only; off = no tickets.', 'dry_run'),
    'sms': ('Conversation and tickets', 'Text the website link', 'live = text the tv.lsp.io link from the number the caller rang (the number must be able to send texts); dry_run = the agent goes through the steps but nothing is sent; off = the agent gives the address aloud only.', 'dry_run'),
    'max_calls': ('Conversation and tickets', 'Calls at once', 'How many calls the agent takes at the same time (1 to 20); callers beyond that wait in the queue. Set 1 to test the queue with two phones.', '6'),
    'queue': ('Conversation and tickets', 'Call queue', 'on = when every line is taken, callers wait in a queue with hold music and can ask for a callback; off = they hear that the lines are busy.', 'on'),
    'ticket_subject_prefix': ('Conversation and tickets', 'Ticket subject prefix', 'Added to the start of every ticket subject.', '[TEST] '),
    'voice': ('Voice and speech', 'Agent voice', 'ElevenLabs voice ID the agent speaks with.', None),
    'ttsProvider': ('Voice and speech', 'Speech provider', 'Text-to-speech service.', None),
    'language': ('Voice and speech', 'Language', 'Speech recognition and voice language.', None),
    'hints': ('Voice and speech', 'Recognition hints', 'Comma-separated words the speech recogniser should expect (names, codes).', None),
    'say_voice': ('Voice and speech', 'Twilio voice', 'Voice for words said outside the AI conversation: the whisper to '
                  'the support team, the transfer no-answer message, queue and busy messages. Must be a Twilio voice '
                  '(default Polly.Olivia-Neural): the agent voice can\'t be used here. The goodbye and call reference '
                  'are said in the agent voice.', None),
    'echoPromptFiltering': ('Voice and speech', 'Echo filtering', "Twilio drops caller words that match what the agent just said. Off by default: "
                            'an answer repeating the agent (a hospital, a name) could vanish. Echo is checked in the app instead.', None),
    'welcomeGreetingInterruptible': ('Voice and speech', 'Greeting can be interrupted by', 'none = the greeting always plays in full.', None),
    'interruptSensitivity': ('Voice and speech', 'Interrupt sensitivity', 'How easily caller speech cuts the agent off; high is the easiest.', None),
    'ignoreBackchannel': ('Voice and speech', 'Ignore "yeah", "uh-huh"', 'Short acknowledgements do not cut the agent off.', None),
    'turnDetection': ('Voice and speech', 'Turn detection', "true = Twilio's model decides when the caller has finished "
                      'speaking, so a pause mid-sentence does not end their turn; false = a silence timer only.', 'true'),
    'speechTimeout': ('Voice and speech', 'Silence that ends a turn', 'Milliseconds of silence after which the caller has '
                      'finished, 600 to 5000, or auto. Must be at least 300 more than the minimum pause below.',
                      "Twilio's default (2000 with turn detection)"),
    'turnMinSilence': ('Voice and speech', 'Minimum pause before a turn can end', 'Milliseconds, 100 to 2000; only '
                       'with turn detection on.', "Twilio's default (300)"),
    'eotThreshold': ('Voice and speech', 'How sure the turn model must be', '0.5 to 0.9: higher waits longer before '
                     'deciding the caller has finished.', "Twilio's default (0.8)"),
    'transfer': ('Transfer to support', 'Transfer to a person', 'on = when a caller explicitly asks for a person, the '
                 'assistant offers to put them through to the support number below, within support hours; off = it '
                 'offers a ticket instead.', 'off'),
    'transfer_number': ('Transfer to support', 'Support number', 'The number transfers ring, for example the support '
                        'team\'s direct line, or your own mobile while testing. Never the number callers dial to reach '
                        'the assistant.', ''),
    'transfer_hours': ('Transfer to support', 'When to transfer', 'business = 8:30 am to 5 pm Brisbane time, Monday to '
                       'Friday (outside them the assistant offers a ticket or a callback); always = at any time, for testing.',
                       'business'),
    'transfer_ring_seconds': ('Transfer to support', 'Ring for', 'Seconds the support number rings (10 to 60) before the '
                              'caller is told nobody is free and a callback ticket is logged.', '30'),
    'transfer_whisper': ('Transfer to support', 'Whisper to staff', 'on = whoever answers hears a short summary first '
                         '(hospital, bed, problem, call reference); the caller does not hear it.', 'on'),
    'transfer_caller_id': ('Transfer to support', 'Number shown on the support phone', 'caller = the caller\'s own '
                           'number; ours = the number they rang.', 'caller'),
    'transcripts': ('Staff pilot', 'Save transcripts', 'Save calls for the Live call, Calls, Reviews and Issues pages.', 'off'),
    'call_reference': ('Staff pilot', 'Call reference', 'Speak a 4-digit call reference at the end of each call.', 'on'),
    'staff_feedback': ('Staff pilot', 'Voice problem reports', 'Let testers say "I want to report a problem" during a call.', 'on'),
}
SETTING_GROUPS = ['Deployment', 'AI model', 'Conversation and tickets', 'Transfer to support', 'Voice and speech', 'Staff pilot', 'Other']


def setting_default(key):
    info = SETTING_INFO.get(key)
    if info and info[3] is not None:
        return info[3]
    if key == 'say_voice':
        return voice_app.SAY_VOICE
    return voice_app.VOICE_DEFAULTS.get(key, '')


def setting_risk(key, old, new):
    """Why a change needs a second click, or None. old/new are effective values ('' = default)."""
    effective = lambda v: v or setting_default(key)
    old, new = effective(old), effective(new)
    if old == new:
        return None
    if key == 'tickets' and new == 'live':
        return 'Calls will create real Zoho Desk tickets that the support team sees and works on.'
    if key == 'tickets' and new == 'off':
        return 'The agent will not be able to log tickets at all: callers who need follow-up get none.'
    if key == 'sms' and new == 'live':
        return ('Callers who ask will be sent a real text with the tv.lsp.io link, charged to the Twilio account. '
                "Check first that the phone number can send texts (in the Twilio Console, under the number's capabilities).")
    if key == 'transfer' and new == 'on':
        return ('Callers who ask for a person will be put through to the support number, which will ring for real. '
                'Check the support number setting first.')
    if key == 'transfer_number':
        return 'Transfers will ring this number from the next call. Check it is right, and not the number callers dial.'
    if key == 'transcripts' and new == 'off':
        return 'Calls will stop being saved: Live call, Calls, Reviews, Issues and Trends get no new data.'
    if key == 'flows' and new == 'off':
        return 'Tickets will be logged by the model directly, without the code-enforced read-back and confirmation.'
    if key == 'staff_feedback' and new == 'off':
        return 'Testers will no longer be able to report problems by voice during calls.'
    if key == 'effort' and new in ('xhigh', 'max'):
        return 'Replies will be slower and cost more; callers wait longer for the first word.'
    if key == 'thinking' and new == 'adaptive':
        return 'The model may think before speaking: in testing this made the slowest replies about a second slower.'
    if key == 'anthropic_model':
        return 'Every call will use a different AI model. Run the tests on it first (Tests page, "thinking" and model settings).'
    if key == 'voice':
        return 'Callers will hear a different voice from the next call. Check the voice ID is correct first.'
    return None


def settings_log():
    if not SETTINGS_LOG.is_file():
        return []
    return [json.loads(line) for line in SETTINGS_LOG.read_text(encoding='utf-8').splitlines() if line.strip()]


def log_setting(key, old, new):
    make_private_dir(SETTINGS_LOG.parent)
    new_file = not SETTINGS_LOG.exists()
    with SETTINGS_LOG.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps({'at': datetime.now().isoformat(timespec='seconds'), 'key': key, 'old': old, 'new': new,
                                 'by': 'dashboard'}, ensure_ascii=False) + '\n')
    if new_file:
        restrict(SETTINGS_LOG)


def setting_row(key, allowed, current, changed):
    """One setting on the Settings page: its description, state and the field to change it."""
    group, label, about, _ = SETTING_INFO.get(key, ('Other', key, '', None))
    default = setting_default(key)
    return group, {
        'key': key, 'label': label, 'about': about, 'current': current, 'default': '' if default is None else str(default),
        'state': 'unset' if current == '' else 'changed' if current != str(default) else 'same',
        'care': key in ('tickets', 'anthropic_model', 'transcripts', 'flows'), 'changed_at': changed['at'] if changed else None,
        'options': ([('', f'default ({default})')] + [(o, o) for o in sorted(allowed)]) if allowed else None,
        'size': 46 if key == 'hints' else 28}


@app.get('/settings')
async def settings_page(saved: str = ''):
    cfg = read_config()
    log = settings_log()
    last = {entry['key']: entry for entry in log}
    groups = {g: [] for g in SETTING_GROUPS}
    for key, allowed in configure.SETTINGS.items():
        group, row = setting_row(key, allowed, str(cfg.get(key, '')), last.get(key))
        groups[group].append(row)
    current_values = {k: str(cfg.get(k, '')) for k in configure.SETTINGS}
    history = [{**x, 'label': SETTING_INFO.get(x['key'], ('', x['key']))[1],
                'undo': current_values.get(x['key']) == x['new'] and n == max(i for i, y in enumerate(log) if y['key'] == x['key'])}
               for n, x in reversed(list(enumerate(log))[-25:])]
    return view('pages/settings.html', 'Settings', '/settings', groups=[(g, rows) for g, rows in groups.items() if rows],
                history=history, saved=SETTING_INFO.get(saved, ('', saved))[1] if saved else '')


@app.post('/settings', dependencies=[auth.requires('owner')])
async def settings_save(request: Request, token: str = Form(''), key: str = Form(...), value: str = Form(''), confirm: str = Form('')):
    check_token(token)
    if key not in configure.SETTINGS:
        raise HTTPException(400, 'Unknown setting')
    cfg = read_config()
    if not cfg:
        raise HTTPException(400, 'No private configuration yet: run configure.py first.')
    old, value = str(cfg.get(key, '')), value.strip()
    if value == '':
        cfg.pop(key, None)
    else:
        try:
            configure.apply_setting(cfg, f'{key}={value}')
        except ValueError as error:
            raise HTTPException(400, str(error))
        value = str(cfg.get(key, ''))  # as saved (a transfer number is normalised to +61...)
    if cfg.get('provider') == 'anthropic':
        import claude_reply
        try:
            claude_reply.request_options(cfg)
        except ValueError as error:
            raise HTTPException(400, f'Not saved: {error}')
    if old == value:
        return RedirectResponse('/settings', status_code=303)
    risk = setting_risk(key, old, value)
    if risk and confirm != 'yes':
        return view('pages/setting_confirm.html', 'Confirm setting', '/settings', key=key, value=value, risk=risk,
                    label=SETTING_INFO.get(key, ('', key))[1],
                    old_text=old or f'default ({setting_default(key)})', new_text=value or f'default ({setting_default(key)})')
    configure.save_config(cfg)
    log_setting(key, old, value)
    # Settings that cost money or change who the caller is talking to are already risk-flagged above;
    # the audit log records every change (safe or risky) with the person who made it.
    auth.audit('setting_change', login=request.state.login, ip=auth.client_ip(request),
               key=key, from_value=old, to_value=value)
    return RedirectResponse(f'/settings?saved={key}#{key}', status_code=303)


FLOWS_DIR = flow_engine.FLOWS_DIR


def _wrap(text, width):
    """Up to two lines of about `width` characters, for SVG text (no automatic wrapping there)."""
    words, lines = str(text).split(), ['']
    for word in words:
        if len(lines[-1]) + len(word) + 1 > width and lines[-1]:
            if len(lines) == 2:
                lines[-1] = lines[-1].rstrip() + '…'
                break
            lines.append('')
        lines[-1] = (lines[-1] + ' ' + word).strip()
    return lines


# Sample values for the example read-back, by kind of field (the flow's own read-back template is used).
SAMPLE_VALUES = {'caller_name': 'Sam Taylor', 'hospital': 'Royal North Shore Hospital', 'bed_id': '5EC0101',
                 'callback_number': '+61400123456',
                 'problem_spoken': "your screen is black and pressing the orange button didn't bring it back",
                 'issue_summary': 'Black screen on the LSPC15mf; one press of the orange button did not help'}


def _field_checks(spec):
    """What the system checks for a field, in plain words (flows.clean_value)."""
    checks = []
    if spec['type'] == 'au_phone':
        checks.append('must be an Australian mobile or landline number')
    elif spec['type'] == 'boolean':
        checks.append('yes or no')
    elif spec.get('say') == 'characters':
        checks.append('must look like a bed number or Device ID; read out one character at a time')
    if spec.get('spoken'):
        checks.append('written as one sentence to the caller ("your screen…"), never "the caller"')
    if spec.get('read_aloud'):
        checks.append('read back to the caller as given, never "the caller"')
    return checks


def flow_chart(flow):
    """Geometry for the flowchart SVG (the `flow_view` macro): start, each step, the end, with the
    read-back's "no" loop and the action's failure branch."""
    node_w, node_h, gap, top = 148, 74, 30, 34
    nodes, x = [], 10
    nodes.append({'x': x, 'w': 118, 'kind': 'start', 'lines': ['Start'], 'sub': ['the caller needs it'], 'number': ''})
    x += 118 + gap
    fields = flow['fields']
    for number, step in enumerate(flow['steps'], 1):
        if step['kind'] == 'collect':
            sub = ', '.join([fields[f]['label'] for f in step.get('fields', []) if not fields[f].get('spoken')]
                            + ([' or '.join(fields[f]['label'] for f in step['one_of'])] if step.get('one_of') else []))
        elif step['kind'] == 'confirm':
            sub = 'caller says yes or no'
        else:
            sub = 'done by the system'
        nodes.append({'x': x, 'w': node_w, 'kind': step['kind'], 'number': number,
                      'lines': _wrap(step['title'], 20), 'sub': _wrap(sub, 28)[:1]})
        x += node_w + gap
    nodes.append({'x': x, 'w': 118, 'kind': 'end', 'lines': ['Done'], 'sub': ['caller told the result'], 'number': ''})
    width = x + 118 + 10
    arrows = [{'x1': a['x'] + a['w'], 'x2': b['x'] - 4, 'y': top + node_h / 2,
               'label': 'yes' if a['kind'] == 'confirm' else ''} for a, b in zip(nodes, nodes[1:])]
    confirm = next((n for n in nodes if n['kind'] == 'confirm'), None)
    action = next((n for n in nodes if n['kind'] == 'action'), None)
    loop = None
    if confirm:
        cx, bottom = confirm['x'] + confirm['w'] / 2, top + node_h
        loop = {'path': f'M{cx + 22},{bottom} C{cx + 46},{bottom + 46} {cx - 46},{bottom + 46} {cx - 22},{bottom + 6}',
                'label_x': cx, 'label_y': bottom + 58, 'label': ['no: fix a detail,', 'read back again']}
    fail = None
    if action:
        cx = action['x'] + action['w'] / 2
        fail = {'x': cx, 'y1': top + node_h, 'y2': top + node_h + 34, 'box_x': cx - 80, 'box_y': top + node_h + 36,
                'lines': ["can't log it: apologise,", "don't try again"]}
    return {'width': width, 'height': top + node_h + 92, 'top': top, 'node_h': node_h, 'nodes': nodes,
            'arrows': arrows, 'loop': loop, 'fail': fail}


def flow_view_data(flow):
    """Everything the Flows page shows for one flow (the `flow_view` macro in templates/_flows.html):
    a summary, the flowchart, a plain-English card per step, an example read-back and the technical
    details (field names, the agent's instructions, the Mermaid text)."""
    fields = flow['fields']
    steps = []
    for number, step in enumerate(flow['steps'], 1):
        card = {'number': number, 'kind': step['kind'], 'title': step['title'], 'instruction': step['instruction'],
                'records': [], 'notes': []}
        if step['kind'] == 'collect':
            card['kind_text'] = 'Collects details'
            names = list(step.get('fields', [])) + list(step.get('also', []))
            for name in names:
                spec = fields[name]
                card['records'].append({'label': spec['label'], 'about': spec.get('ask', ''),
                                        'optional': name in step.get('also', []) or spec.get('optional'),
                                        'checks': _field_checks(spec)})
            if step.get('one_of'):
                labels = [fields[f]['label'] for f in step['one_of']]
                card['records'].append({'label': ' or '.join(labels), 'optional': False,
                                        'about': ' — or — '.join(fields[f].get('ask', '') for f in step['one_of']),
                                        'checks': _field_checks(fields[step['one_of'][0]])})
            card['notes'].append('Each detail is checked as it is recorded, and card numbers are always refused; '
                                 'a detail that fails a check is asked for again.')
        elif step['kind'] == 'confirm':
            card['kind_text'] = 'Checks with the caller'
            card['notes'] += ['The system writes the read-back from the details, word for word (see the example below).',
                              'The caller must answer in a later turn: the assistant can\'t say yes for them.',
                              '"No" → the assistant asks what to change, records it, and reads everything back again.']
        else:
            card['kind_text'] = 'Done by the system'
            card['notes'] += ['Runs only after the caller has said yes to the read-back.',
                              'The assistant can\'t run it directly, and at most one ticket is logged per call.']
        steps.append(card)
    session = {'caller_turns': 1, 'flow': {'id': flow['id'], 'confirmed': False, 'readback': None, 'readback_turn': None,
                                           'result': None, 'values': {}}}
    for name, spec in fields.items():
        if name in SAMPLE_VALUES:
            session['flow']['values'][name] = SAMPLE_VALUES[name]
        elif spec['type'] != 'boolean' and not spec.get('optional'):
            session['flow']['values'][name] = f'[{spec["label"].lower()}]'
    try:
        example = flow_engine.FlowEngine(session, {flow['id']: flow}, {})._readback()
    except (KeyError, ValueError, IndexError):
        example = None
    required = [spec['label'] for spec in fields.values() if not spec.get('optional') and not spec.get('spoken')]
    required += [' or '.join(fields[f]['label'] for f in step['one_of']) for step in flow['steps'] if step.get('one_of')]
    return {'title': flow['title'], 'use_when': flow['use_when'], 'on_success': flow['on_success'],
            'on_failure': flow['on_failure'], 'collects': required, 'steps': steps, 'chart': flow_chart(flow),
            'example': example, 'mermaid': flow_engine.mermaid(flow),
            'fields': [{'name': name, 'label': spec['label'], 'type': spec['type'], 'optional': spec.get('optional'),
                        'ask': spec.get('ask', '')} for name, spec in fields.items()]}


RESTART_NOTE = ('The voice agent reads flows when it starts: restart the agent for calls to use this version '
                '(run.ps1 on a PC; on the server, rebuild it, see docs/home-server.md).')
TEMPLATES.globals['restart_note'] = RESTART_NOTE


@app.get('/flows')
async def flows_page(saved: str = ''):
    try:
        defs = flow_engine.load_flows(FLOWS_DIR)
    except flow_engine.FlowError as error:
        return view('pages/flows.html', 'Flows', '/flows', error=str(error))
    flows = [{'title': flow['title'], 'id': flow['id'], 'version': flow.get('version', '1.0'), 'view': flow_view_data(flow),
              'history': list(reversed(flow.get('change_history', [])))} for flow in defs.values()]
    return view('pages/flows.html', 'Flows', '/flows', error=None, flows=flows, saved=saved, editing=EDITING,
                flows_on=read_config().get('flows', 'on') != 'off')


def flow_id_checked(value):
    if not re.fullmatch(r'[a-z][a-z0-9_]{1,40}', value or ''):
        raise HTTPException(404)
    try:
        path = flow_edit.flow_path(FLOWS_DIR, value)
    except flow_edit.EditError:
        raise HTTPException(404)
    return json.loads(path.read_text(encoding='utf-8'))


def flow_form_data(current, proposed, role='', note='', error='', raw_json=None):
    """The flow edit form (the `flow_form` macro in templates/_flows.html): wording and field options
    as inputs; the whole flow as JSON under Advanced."""
    top = [(key, label, proposed.get(key, ''), 1 if key == 'title' else 2)
           for key, label in [('title', 'Title'), ('use_when', 'Start this flow when (the agent sees this)'),
                              ('on_success', 'After success, the agent should'), ('on_failure', 'If the action fails, the agent should')]]
    json_text = raw_json if raw_json is not None else flow_edit.dumps({k: v for k, v in proposed.items() if k not in ('version', 'change_history')})
    return {'id': current['id'], 'title': current['title'], 'version': current.get('version', '1.0'),
            'next_version': flow_edit.bump(current.get('version', '1.0')), 'error': error, 'top': top,
            'fields': list(proposed['fields'].items()), 'steps': proposed['steps'], 'raw': raw_json is not None,
            'json': json_text, 'role': role, 'note': note}


def flow_edit_view(value, *form_args, **form_kwargs):
    return view('pages/flow_edit.html', f'Edit {value}', '/flows', form=flow_form_data(*form_args, **form_kwargs))

def proposed_flow(current, form):
    """The edited flow from the submitted form, or (None, raw JSON text, error) when the JSON does not parse."""
    if form.get('use_json'):
        raw = str(form.get('json', ''))
        try:
            return json.loads(raw), None
        except ValueError as error:
            return None, (raw, f'The JSON is not valid: {error}')
    return flow_edit.from_form(current, form), None


@app.get('/flows/{value}/edit', dependencies=[auth.requires('owner')])
async def flow_edit_page(value: str):
    require_editing()
    current = flow_id_checked(value)
    return flow_edit_view(value, current, current)


@app.post('/flows/{value}/preview', dependencies=[auth.requires('owner')])
async def flow_preview(value: str, request: Request):
    form = dict((await request.form()).items())
    check_token(form.get('token'))
    require_editing()
    current = flow_id_checked(value)
    role, note = form.get('role', ''), form.get('note', '')
    try:
        new, bad = proposed_flow(current, form)
    except flow_edit.EditError as error:
        return flow_edit_view(value, current, current, role, note, str(error))
    if bad:
        return flow_edit_view(value, current, current, role, note, bad[1], raw_json=bad[0])
    try:
        if form.get('version') != current.get('version', '1.0'):
            raise flow_edit.EditError('This flow was changed since you opened it; reload and edit again.')
        change = flow_edit.plan(value, new, role, note, FLOWS_DIR)
    except flow_edit.EditError as error:
        if form.get('use_json'):  # draw the form from the saved flow; keep the JSON as typed
            return flow_edit_view(value, current, current, role, note, str(error), raw_json=str(form.get('json', '')))
        return flow_edit_view(value, current, new, role, note, str(error))
    return view('pages/flow_check.html', f'Check {value}', '/flows', flow_title=current['title'], change=change, role=role,
                note=note, value=value, version=current.get('version', '1.0'), view=flow_view_data(change['new']),
                proposed_json=flow_edit.dumps({k: v for k, v in new.items() if k not in ('version', 'change_history')}))


@app.post('/flows/{value}/back', dependencies=[auth.requires('owner')])
async def flow_back(value: str, request: Request):
    form = dict((await request.form()).items())
    check_token(form.get('token'))
    require_editing()
    current = flow_id_checked(value)
    try:
        proposed = json.loads(form.get('json', ''))
    except ValueError:
        proposed = current
    return flow_edit_view(value, current, proposed, form.get('role', ''), form.get('note', ''))


@app.post('/flows/{value}/save', dependencies=[auth.requires('owner')])
async def flow_save(value: str, request: Request):
    form = dict((await request.form()).items())
    check_token(form.get('token'))
    require_editing()
    current = flow_id_checked(value)
    try:
        new = json.loads(form.get('json', ''))
        flow_edit.save(value, new, form.get('role', ''), form.get('note', ''), FLOWS_DIR, expected_version=form.get('version'))
    except (ValueError, flow_edit.EditError) as error:
        return flow_edit_view(value, current, current, form.get('role', ''), form.get('note', ''), str(error))
    return RedirectResponse(f'/flows?saved={value}', status_code=303)


# How the assistant uses each source, in plain words (knowledge.DELIVERY), and the registry's readiness codes.
DELIVERY_GROUPS = [('core', 'Always known to the assistant', 'Included in every reply, so the assistant can answer at once.'),
                   ('guide', 'Screen guides', 'Opened once the assistant knows which screen the caller has; until then it sees only the "use when" text.'),
                   ('search', 'Looked up when needed', 'Searched for the sections that answer the question.'),
                   (None, 'Not used by the assistant', 'Kept for reference or review; the assistant never sees these.')]
READINESS_TEXT = {'development_ready': 'approved for testing', 'reference_only': 'reference only', 'retired': 'retired'}
TEMPLATES.globals.update(READINESS_TEXT=READINESS_TEXT, DELIVERY_TEXT={g[0]: g[1] for g in DELIVERY_GROUPS})


@app.get('/knowledge')
async def knowledge_page():
    registry = json.loads((LIBRARY / 'registry.json').read_text(encoding='utf-8'))
    core, error, core_pct = None, None, 0
    try:
        chars = len(Library(LIBRARY).system_text())
        core, core_pct = f'{chars:,}', min(100, round(100 * chars / CORE_LIMIT))
    except Exception as problem:
        error = str(problem)
    sources = []
    for item in registry['entries']:
        path = LIBRARY / item['path']
        sources.append({'id': item['id'], 'name': item.get('name', ''), 'version': item['version'], 'mode': DELIVERY.get(item['id']),
                        'readiness': item['readiness'],
                        'ok': path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == item.get('content_sha256'),
                        'size': f'{path.stat().st_size if path.exists() else 0:,}',
                        # cut before escaping (the template escapes), so a cut never splits an entity like &amp;
                        'about': item.get('description', '')[:160],
                        'readiness_text': READINESS_TEXT.get(item['readiness'], item['readiness'].replace('_', ' '))})
    groups = [{'mode': mode, 'name': name, 'about': about, 'sources': [s for s in sources if s['mode'] == mode]}
              for mode, name, about in DELIVERY_GROUPS]
    return view('pages/knowledge.html', 'Knowledge', '/knowledge', core=core, error=error, core_limit=f'{CORE_LIMIT:,}',
                core_pct=core_pct, sources=sources, groups=[g for g in groups if g['sources']])


def source_id(value):
    if not re.fullmatch(r'KB-[A-Z0-9-]{1,40}', value or ''):
        raise HTTPException(404)
    return value


def knowledge_item(value):
    registry = knowledge_edit.load_registry(LIBRARY)
    try:
        return knowledge_edit.entry(registry, source_id(value))
    except knowledge_edit.EditError:
        raise HTTPException(404)


def related_checks(sid):
    """Rows of retrieval-checks.csv and scenarios that name this source."""
    import csv
    checks = []
    path = LIBRARY / 'retrieval-checks.csv'
    if path.is_file():
        checks = [r for r in csv.DictReader(path.read_text(encoding='utf-8').splitlines()) if sid in r.get('expected_source_or_flow', '')]
    scenarios = [s for s in json.loads(harness.SCENARIOS.read_text(encoding='utf-8'))['scenarios'] if sid in json.dumps(s)]
    return checks, scenarios


@app.get('/knowledge/{value}')
async def knowledge_source(value: str, saved: str = ''):
    item = knowledge_item(value)
    path = knowledge_edit.content_path(LIBRARY, item) if item['path'].endswith('.md') else None
    text = path.read_text(encoding='utf-8') if path and path.is_file() else ''
    ok = path is not None and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == item.get('content_sha256')
    mode = DELIVERY.get(item['id'])
    checks, scenarios = related_checks(item['id'])
    archive = sorted((LIBRARY / 'content' / 'archive').glob(f'{path.stem}-v*.md')) if path else []
    return view('pages/knowledge_source.html', item.get('name') or item['id'], '/knowledge', item=item, mode=mode, ok=ok,
                saved=saved, can_edit=bool(path and EDITING and auth.role_allows(_current_user.get()[1], 'owner')), prose=Markup(markdown(text)) if text else None, checks=checks,
                scenarios=scenarios, history=list(reversed(item.get('change_history', []))), archive=[p.name for p in archive])


def knowledge_form_data(item, text, description, role='', note='', error=''):
    """The knowledge edit form (the `edit_form` macro in templates/_knowledge.html)."""
    mode = DELIVERY.get(item['id'])
    limit = CORE_LIMIT if mode == 'core' else knowledge_edit.GUIDE_LIMIT if mode == 'guide' else None
    return {'id': item['id'], 'name': item.get('name', item['id']), 'version': item['version'],
            'next_version': knowledge_edit.bump(item['version']), 'mode': mode,
            'limit_text': (f' · limit {limit:,} characters' + (' for all core text together' if mode == 'core' else '')) if limit else '',
            'error': error, 'text': text, 'description': description, 'role': role, 'note': note}


def knowledge_edit_view(item, *form_args, **form_kwargs):
    return view('pages/knowledge_edit.html', f'Edit {item["id"]}', '/knowledge',
                form=knowledge_form_data(item, *form_args, **form_kwargs))


@app.get('/knowledge/{value}/edit', dependencies=[auth.requires('owner')])
async def knowledge_edit_page(value: str):
    require_editing()
    item = knowledge_item(value)
    path = knowledge_edit.content_path(LIBRARY, item)
    return knowledge_edit_view(item, path.read_text(encoding='utf-8'), item.get('description', ''))


@app.post('/knowledge/{value}/preview', dependencies=[auth.requires('owner')])
async def knowledge_preview(value: str, token: str = Form(''), version: str = Form(''), text: str = Form(''),
                            description: str = Form(''), role: str = Form(''), note: str = Form('')):
    check_token(token)
    require_editing()
    item = knowledge_item(value)
    try:
        if version != item['version']:
            raise knowledge_edit.EditError('This document was changed since you opened it; your text is kept below, compare it with the new version.')
        change = knowledge_edit.plan(item['id'], text, description, role, note, LIBRARY)
    except knowledge_edit.EditError as error:
        return knowledge_edit_view(item, text, description, role, note, str(error))
    size = None
    if change['knowledge_after'] is not None and change['mode'] == 'core':
        size = {'kind': 'core', 'before': f'{change["knowledge_before"]:,}', 'after': f'{change["knowledge_after"]:,}',
                'limit': f'{CORE_LIMIT:,}'}
    elif change['knowledge_after'] is not None and change['mode'] == 'guide':
        size = {'kind': 'guide', 'length': f'{len(change["new_text"]):,}', 'limit': f'{knowledge_edit.GUIDE_LIMIT:,}'}
    return view('pages/knowledge_check.html', f'Check {item["id"]}', '/knowledge', item=item, change=change, size=size,
                role=role, note=note, text=text, description=description, preview=Markup(markdown(change['new_text'])))


@app.post('/knowledge/{value}/back', dependencies=[auth.requires('owner')])
async def knowledge_back(value: str, token: str = Form(''), text: str = Form(''), description: str = Form(''),
                         role: str = Form(''), note: str = Form('')):
    check_token(token)
    require_editing()
    item = knowledge_item(value)
    return knowledge_edit_view(item, text, description, role, note)


@app.post('/knowledge/{value}/save', dependencies=[auth.requires('owner')])
async def knowledge_save(value: str, token: str = Form(''), version: str = Form(''), text: str = Form(''),
                         description: str = Form(''), role: str = Form(''), note: str = Form('')):
    check_token(token)
    require_editing()
    item = knowledge_item(value)
    try:
        knowledge_edit.save(item['id'], text, description, role, note, LIBRARY, expected_version=version)
    except knowledge_edit.EditError as error:
        return knowledge_edit_view(item, text, description, role, note, str(error))
    return RedirectResponse(f'/knowledge/{item["id"]}?saved=1', status_code=303)


# ------------------------------------------------------------------ issues

STATUS_PILL = {'new': 'info', 'open': 'warn', 'fixed': 'ok', 'dismissed': 'grey'}
CHECK_PILL = {'verified': 'ok', 'passing': 'ok', 'failing': 'bad', 'waiting': 'warn', 'not run': 'grey'}


def scenario_results():
    """Scenario id -> [(passed, run started)], newest run first."""
    found = {}
    for run in harness_runs():
        for r in run['data']['results']:
            found.setdefault(r['id'], []).append((r['passed'], run['data']['settings'].get('started', '')))
    return found


def scenario_ids():
    return [s['id'] for s in json.loads(harness.SCENARIOS.read_text(encoding='utf-8'))['scenarios']]


TEMPLATES.globals.update(STATUS_PILL=STATUS_PILL, CHECK_PILL=CHECK_PILL, ISSUE_STATUSES=issue_store.STATUSES)


def issue_id(value):
    if not re.fullmatch(r'ISS-\d{3,6}', value or ''):
        raise HTTPException(404)
    return value


def issue_rows(rows, results):
    """The issues table's rows (the `issues_table` macro in templates/pages/issues.html)."""
    return [{**i, 'source_label': issue_store.SOURCES[i['source']],
             'call_url': call_url(i['call_file']) if i.get('call_file') else None,
             'check': issue_store.verification(i, results) if i['scenario'] else None} for i in rows]


@app.get('/issues')
async def issues_page(status: str = 'active', q: str = '', category: str = '', source: str = '', added: str = ''):
    issue_store.sync()
    data = issue_store.load()
    everything = data['issues']
    counts = {s: sum(i['status'] == s for i in everything) for s in issue_store.STATUSES}
    rows = [i for i in everything if (i['status'] in issue_store.ACTIVE if status == 'active' else status == 'all' or i['status'] == status)
            and (not category or i['category'] == category) and (not source or i['source'] == source)
            and (not q or q.lower() in (i['title'] + ' ' + i['detail'] + ' ' + i['reference'] + ' ' + i['id']).lower())]
    rows.sort(key=lambda i: i['created'], reverse=True)  # newest first within each status
    rows.sort(key=lambda i: list(issue_store.STATUSES).index(i['status']))
    tabs = [('active', f'Needs action ({counts["new"] + counts["open"]})')] + \
           [(s, f'{label} ({counts[s]})') for s, label in issue_store.STATUSES.items()] + [('all', f'All ({len(everything)})')]
    themes = {}
    for i in everything:
        if i['status'] in issue_store.ACTIVE:
            themes[i['title']] = themes.get(i['title'], 0) + 1
    common = [{'title': t, 'q': quote(t), 'count': n}
              for n, t in sorted(((n, t) for t, n in themes.items() if n > 1), reverse=True)[:5]]
    return view('pages/issues.html', 'Issues', '/issues', tabs=tabs, status=status, q=q, category=category, source=source,
                added=added, categories=issue_store.CATEGORIES, sources=list(issue_store.SOURCES.items()),
                statuses=list(issue_store.STATUSES.items()), common=common, rows=issue_rows(rows, scenario_results()))


@app.post('/issues/bulk', dependencies=[auth.requires('admin')])
async def issues_bulk(token: str = Form(''), ids: list[str] = Form([]), status: str = Form(''), note: str = Form(''),
                      back: str = Form('active')):
    check_token(token)
    if status not in issue_store.STATUSES:
        raise HTTPException(400, 'Unknown status.')
    try:
        issue_store.update([issue_id(i) for i in ids], status=status, note=note)
    except KeyError:
        raise HTTPException(404)
    target = back if back in (*issue_store.STATUSES, 'active', 'all') else 'active'
    return RedirectResponse(f'/issues?status={target}', status_code=303)


@app.post('/issues/new', dependencies=[auth.requires('admin')])
async def issues_new(token: str = Form(''), title: str = Form(''), detail: str = Form(''), reference: str = Form(''),
                     category: str = Form('unsorted')):
    check_token(token)
    if reference and not re.fullmatch(r'\d{4}', reference):
        raise HTTPException(400, 'A call reference is four digits.')
    try:
        issue = issue_store.add(title[:300], detail[:4000], reference, category)
    except ValueError as error:
        raise HTTPException(400, str(error))
    return RedirectResponse(f'/issues?added={issue["id"]}', status_code=303)


@app.get('/issues.csv')
async def issues_csv():
    import csv
    import io
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['id', 'created', 'call_reference', 'source', 'category', 'title', 'detail', 'status', 'scenario_id',
                     'fixed_in', 'fixed_at'])
    for i in issue_store.load()['issues']:
        writer.writerow([i['id'], i['created'], i['reference'], i['source'], i['category'], i['title'], i['detail'],
                         i['status'], i['scenario'], i['fixed_in'], i['fixed_at']])
    return PlainTextResponse(out.getvalue(), media_type='text/csv; charset=utf-8',
                             headers={'Content-Disposition': f'attachment; filename="issues-{datetime.now():%Y%m%d}.csv"'})


@app.get('/issues/{value}')
async def issue_page(value: str, saved: str = ''):
    data = issue_store.load()
    issue = issue_store.get(data, issue_id(value))
    if issue is None:
        raise HTTPException(404)
    results = scenario_results()
    check = issue_store.verification(issue, results)
    others = [i for i in data['issues'] if i['id'] != issue['id'] and i['title'] == issue['title'] and i['status'] in issue_store.ACTIVE]
    call = None
    if issue.get('call_file') and (transcripts.FOLDER / issue['call_file']).is_file():
        info = transcripts.summary(transcripts.FOLDER / issue['call_file'])
        call = {'reference': info['reference'], 'at': info['at'], 'turns': info['turns'], 'url': call_url(issue['call_file']),
                'conversation': transcript_parts(info['records'])}
    steps = [('Confirm it is a real problem (set Open) or dismiss it', issue['status'] != 'new'),
             ('Link a test scenario that reproduces it', bool(issue['scenario'])),
             ('Fix it, restart, and set Fixed', issue['status'] == 'fixed'),
             ('Run the scenario: it must pass after the fix', bool(check and check['state'] == 'verified'))]
    return view('pages/issue.html', issue['id'], '/issues', issue=issue, check=check, others=others, saved=saved,
                title_q=quote(issue['title']), source_label=issue_store.SOURCES[issue['source']], call=call, steps=steps,
                statuses=list(issue_store.STATUSES.items()), categories=issue_store.CATEGORIES, scenario_ids=scenario_ids(),
                can_make=bool(issue.get('call_file') and not issue['scenario'] and EDITING))


@app.post('/issues/{value}', dependencies=[auth.requires('admin')])
async def issue_save(value: str, token: str = Form(''), status: str = Form(''), category: str = Form(''),
                     scenario: str = Form(''), note: str = Form('')):
    check_token(token)
    if scenario and scenario not in scenario_ids():
        raise HTTPException(400, 'Unknown scenario.')
    try:
        issue_store.update([issue_id(value)], status=status or None, category=category or None, scenario=scenario, note=note)
    except KeyError:
        raise HTTPException(404)
    except ValueError as error:
        raise HTTPException(400, str(error))
    return RedirectResponse(f'/issues/{value}?saved=1', status_code=303)


@app.post('/issues/{value}/scenario', dependencies=[auth.requires('admin')])
async def issue_scenario(value: str, token: str = Form('')):
    check_token(token)
    require_editing()
    issue = issue_store.get(issue_store.load(), issue_id(value))
    if issue is None or not issue.get('call_file'):
        raise HTTPException(404)
    info = transcripts.summary(call_path(issue['call_file']))
    key = info['reference'] or info['caller']
    if not key:
        raise HTTPException(400, 'This call has no reference or caller digits to look it up by.')
    try:
        scenario = harness.scenario_from_call(key)
    except SystemExit as stop:
        raise HTTPException(409, str(stop))
    if scenario['id'] in scenario_ids():  # another issue from this call already made it: share it
        issue_store.update([issue['id']], scenario=scenario['id'], note='linked the scenario already made from this call')
    else:
        scenario['judge'] = list(scenario.get('judge', [])) + [f'Does not repeat this problem: {issue["title"]}']
        harness.add_scenario(scenario)
        issue_store.update([issue['id']], scenario=scenario['id'],
                           note='draft scenario made from the call; edit its expectations in scenarios.json')
    return RedirectResponse(f'/issues/{value}?saved=1', status_code=303)


@app.post('/issues/{value}/test', dependencies=[auth.requires('owner')])
async def issue_test(value: str, token: str = Form('')):
    check_token(token)
    issue = issue_store.get(issue_store.load(), issue_id(value))
    if issue is None or not issue['scenario'] or not re.fullmatch(r'[A-Za-z0-9-]+', issue['scenario']):
        raise HTTPException(404)
    command = [sys.executable, 'harness.py', '--budget', '0.25', '--repeat', '1', '--only', issue['scenario']]
    title = f"Test {issue['scenario']} for {issue['id']}"
    return RedirectResponse(f'/jobs/{start_job(title, command)}', status_code=303)


@app.get('/live')
async def live_page():
    return view('pages/live.html', 'Live call', '/live')


@app.get('/live/feed')
async def live_feed(since: str = '', call: str = ''):
    """The live panel's content: every call in progress, with the chosen one (or the newest) in full."""
    live = active_calls()
    files = transcripts._calls()
    chosen = next((p for p in live if p.stem == call), live[0] if live else None)
    latest = chosen or (files[-1] if files else None)
    waiting = waiting_callers()
    sig = ('|'.join(f'{p.name}:{p.stat().st_size}' for p in live) + f'>{latest.name if latest else ""}:{latest.stat().st_size if latest else 0}'
           + '~' + ','.join(f"{w['caller']}{w['waited']}" for w in waiting))
    if since == sig:
        return JSONResponse({'same': True})
    calls_on = []
    for p in live:
        info = transcripts.summary(p)
        calls_on.append({'id': p.stem, 'reference': info['reference'], 'caller': info['caller'], 'at': info['at'],
                         'turns': info['turns'], 'on': p == chosen})
    if chosen is None:
        last = None
        if latest:
            info = transcripts.summary(latest)
            last = {**info, 'url': call_url(latest.name)}
        html = render('live_feed.html', active=False, calls_on=[], waiting=waiting, last=last,
                      transcripts_on=read_config().get('transcripts') == 'on')
        return JSONResponse({'sig': sig, 'active': 0, 'waiting': len(waiting), 'call': '', 'html': html})
    info = transcripts.summary(chosen)
    html = render('live_feed.html', active=True, calls_on=calls_on, waiting=waiting, call={**info, 'url': call_url(chosen.name)},
                  figures=call_stats(info), conversation=transcript_parts(info['records']))
    return JSONResponse({'sig': sig, 'active': len(live), 'waiting': len(waiting), 'call': chosen.stem, 'html': html})


def waiting_callers():
    """Callers in the queue now (the agent's queue.json): last digits and how long they have waited."""
    now = datetime.now()
    out = []
    for w in call_queue.read_state()['waiting']:
        try:
            seconds = int((now - datetime.fromisoformat(w['at'])).total_seconds())
        except (ValueError, KeyError):
            seconds = 0
        out.append({'caller': w.get('caller') or '???', 'position': w.get('position'), 'waited': f'{seconds // 60}:{seconds % 60:02d}'})
    return out


def queue_counts():
    """Today's waits in the queue (pilot_log.QUEUE_LOG), and the callback requests of the last 7 days."""
    try:
        events = pilot_log.read_queue()
    except (OSError, ValueError):
        events = []
    today = today_shown()
    def age(e):
        try:
            return (today - to_shown(e['at']).date()).days
        except (ValueError, KeyError):
            return 99
    todays = [e for e in events if age(e) == 0]
    answered = [e for e in todays if e['kind'] == 'answered']
    longest = max((e['waited'] for e in todays if e['kind'] in ('answered', 'gave_up', 'callback', 'left')), default=0)
    callbacks = []
    for i, e in enumerate(events):  # each callback with its ticket (logged in the background just after)
        if e['kind'] == 'callback' and age(e) < 7:
            follow = next((f for f in events[i + 1:i + 20] if f['kind'] in ('callback_ticket', 'callback_ticket_failed')
                           and f.get('caller') == e.get('caller')), None)
            callbacks.append({**e, 'ticket': (follow or {}).get('ticket'),
                              'ticket_failed': bool(follow and follow['kind'] == 'callback_ticket_failed')})
    callbacks.reverse()
    return {'joined': sum(e['kind'] == 'joined' for e in todays), 'answered': len(answered),
            'gave_up': sum(e['kind'] == 'gave_up' for e in todays), 'callbacks_today': sum(e['kind'] == 'callback' for e in todays),
            'longest': f'{longest // 60}:{longest % 60:02d}',
            'callbacks': callbacks}


def busy_counts():
    """Callers who heard "all our lines are busy": today and in the last 7 days (pilot_log.BUSY_LOG)."""
    try:
        busy = pilot_log.read_busy()
    except (OSError, ValueError):
        return {'today': 0, 'week': 0, 'last': None}
    today = today_shown()
    days = [(today - to_shown(b['at']).date()).days for b in busy]
    return {'today': sum(d == 0 for d in days), 'week': sum(0 <= d < 7 for d in days), 'last': busy[-1]['at'] if busy else None}


# ------------------------------------------------------------------ documentation

REPO = HERE.parent
# Documents for everyone who signs in (staff testers and the project team).
STAFF_DOCS = [
    ('For testers', ['staff-testing.md', 'assistant-capabilities.md']),
    ('Using the dashboard', ['dashboard-guide.md']),
]
# Everything else in docs/ and the READMEs: for admins only (shown, and served, to no other role).
TECH_DOCS = [
    ('Testing', ['testing.md']),
    ('How it works', ['technical-reference.pdf', 'flows.md', 'knowledge.md', 'voice-agent.md', 'knowledge-library.md', 'mock-backend.md']),
    ('Rules, decisions and plans', ['business-rules.md', 'issue-register.csv', 'production.md', 'deployment-plan.md', 'home-server.md', 'overview.md']),
]
STAFF_DOC_NAMES = {n for _, names in STAFF_DOCS for n in names}


def doc_allowed(name):
    """Staff documents for every role; the technical documents for admins only."""
    return name in STAFF_DOC_NAMES or auth.role_allows(_current_user.get()[1], 'owner')


EXPECT_TEXT = {'tools_called': 'Must use', 'tools_not_called': 'Must not use', 'said_any': 'Must say one of',
               'said_none': 'Must never say', 'ticket_args': 'Ticket details must include'}


def doc_index():
    """Documents the dashboard may show: name -> path. Only these names are ever served."""
    found = {}
    folder = REPO / 'docs'
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.suffix in ('.md', '.csv', '.pdf', '.html') and path.is_file():
                found[path.name] = path
    for name, path in [('overview.md', REPO / 'README.md'), ('voice-agent.md', HERE / 'README.md'),
                       ('knowledge-library.md', LIBRARY / 'README.md')]:
        if path.is_file():
            found[name] = path
    return found


def doc_info(name, path):
    title, about = name.rsplit('.', 1)[0].replace('-', ' ').capitalize(), ''
    if path.suffix == '.md':
        lines = path.read_text(encoding='utf-8').splitlines()
        heading = next((l for l in lines if l.startswith('# ')), None)
        if heading:
            title = heading[2:].strip()
            rest = lines[lines.index(heading) + 1:]
            para = []
            for line in rest:
                if line.strip() and not line.startswith(('#', '|', '-', '`')):
                    para.append(line.strip())
                elif para:
                    break
            about = ' '.join(para)
    elif path.suffix == '.pdf':
        title, about = 'Technical reference (PDF)' if 'technical' in name else title, 'Architecture, call handling and the AI conversation component.'
    elif path.suffix == '.csv':
        about = 'Spreadsheet register.'
    about = re.sub(r'[`*]', '', about)
    return title, (about[:150] + '…') if len(about) > 150 else about


@app.get('/docs')
async def docs_page():
    docs = doc_index()
    runs = harness_runs()
    scenarios = json.loads(harness.SCENARIOS.read_text(encoding='utf-8'))['scenarios']
    changed = lambda p: datetime.fromtimestamp(p.stat().st_mtime).strftime('%d %b %Y')

    def card(href, title, about, foot):
        return {'href': href, 'title': title, 'about': about, 'foot': foot}
    def cards(names):
        return [card(f'/docs/view/{n}', *doc_info(n, docs[n]), f'updated {changed(docs[n])}') for n in names if n in docs]
    sections = [{'name': group, 'cards': cards(names)} for group, names in STAFF_DOCS]
    sections[0]['cards'].append(card('/docs/scenarios', 'Test scenarios',
                                     f'The {len(scenarios)} test conversations: what the caller says, and what the '
                                     'assistant must and must not do.', 'always current'))
    sections[1]['cards'].append(card('/flows', 'How a ticket is logged', 'The ticket flow as a flowchart, step by '
                                     'step, with what the caller hears at the read-back.', 'always current'))
    technical = []
    if doc_allowed('technical-reference.pdf'):  # admins
        used = set(STAFF_DOC_NAMES)
        for group, names in TECH_DOCS:
            technical.append({'name': group, 'cards': cards(names)})
            used.update(names)
        other = [n for n in docs if n not in used and not (n.endswith('.html') and n[:-5] + '.pdf' in docs)]
        if other:
            technical.append({'name': 'Other', 'cards': cards(other)})
    return view('pages/docs.html', 'Documentation', '/docs', sections=sections, technical=technical,
                runs=runs[:5] if technical else [])


@app.get('/docs/view/{name}')
async def doc_view(name: str):
    docs = doc_index()
    if name not in docs or not doc_allowed(name):
        raise HTTPException(404)
    path = docs[name]
    title, _ = doc_info(name, path)
    context = {'name': name, 'kind': path.suffix[1:], 'html_version': None, 'prose': None, 'rows': None,
               'path': path.relative_to(REPO).as_posix(),
               'changed': datetime.fromtimestamp(path.stat().st_mtime).strftime('%d %b %Y %H:%M')}
    if path.suffix == '.md':
        context['prose'] = Markup(markdown(path.read_text(encoding='utf-8')))
    elif path.suffix == '.csv':
        import csv
        context['rows'] = list(csv.reader(path.read_text(encoding='utf-8').splitlines()))
    elif path.suffix == '.pdf' and (path.with_suffix('.html')).is_file():
        context['html_version'] = path.with_suffix('.html').name
    return view('pages/doc_view.html', title, '/docs', **context)


@app.get('/docs/file/{name}')
async def doc_file(name: str):
    docs = doc_index()
    if name not in docs or not doc_allowed(name):
        raise HTTPException(404)
    path = docs[name]
    types = {'.pdf': 'application/pdf', '.html': 'text/html; charset=utf-8', '.md': 'text/plain; charset=utf-8',
             '.csv': 'text/plain; charset=utf-8'}
    # Shown inline; an HTML document is sandboxed (no scripts, no same-origin access to the dashboard).
    # (A sandbox header would stop the browser's PDF viewer, so it is only added for HTML.)
    headers = {'X-Content-Type-Options': 'nosniff'}
    if path.suffix == '.html':
        headers['Content-Security-Policy'] = 'sandbox'
    return FileResponse(path, media_type=types[path.suffix], content_disposition_type='inline', filename=path.name,
                        headers=headers)


def expect_lines(expect):
    lines = []
    for key, value in expect.items():
        if key == 'finish':
            lines.append('Must not end the call' if value == 'none' else f'Must end the call ({value})')
        elif key == 'ticket':
            lines.append('Must log a ticket' if value else 'Must not log a ticket')
        elif isinstance(value, list):
            lines.append(f'{EXPECT_TEXT.get(key, key)}: ' + ', '.join(f'“{v}”' if key.startswith('said') else str(v) for v in value))
        elif isinstance(value, dict):
            lines.append(f'{EXPECT_TEXT.get(key, key)}: ' + ', '.join(f'{k} = {v}' for k, v in value.items()))
        else:
            lines.append(f'{EXPECT_TEXT.get(key, key)}: {value}')
    return lines


@app.get('/docs/scenarios')
async def scenarios_page(tag: str = '', q: str = ''):
    data = json.loads(harness.SCENARIOS.read_text(encoding='utf-8'))
    scenarios = data['scenarios']
    tags = sorted({t for s in scenarios for t in s.get('tags', [])})
    latest = {}
    for run in harness_runs():  # newest first: keep each scenario's most recent result
        for r in run['data']['results']:
            latest.setdefault(r['id'], (r['passed'], run['name']))
    shown = [s for s in scenarios if (not tag or tag in s.get('tags', []))
             and (not q or q.lower() in json.dumps(s, ensure_ascii=False).lower())]
    cards = []
    for s in shown:
        caller = s['caller']
        scripted = 'script' in caller
        cards.append({'id': s['id'], 'title': s['title'], 'tags': s.get('tags', []), 'result': latest.get(s['id']),
                      'kind': ('Scripted caller (says these lines in order)' if scripted else
                               f'Simulated caller (an AI plays this part, up to {caller.get("max_turns", "?")} turns)'),
                      'script': caller['script'] if scripted else None, 'brief': caller.get('brief'),
                      'checks': expect_lines(s.get('expect', {})), 'judged': s.get('judge', [])})
    return view('pages/scenarios.html', 'Training scenarios', '/docs', about=data.get('about', ''), q=q, tag=tag,
                tags=tags, shown=cards, total=len(scenarios))


@app.on_event('startup')
async def seed_accounts():
    """First start on this version: the .env accounts become accounts.json, managed on the Accounts page."""
    with suppress(OSError, ValueError):
        auth.seed_accounts()


# Results of an account change, shown on the Accounts page (codes, so no free text goes through the URL).
ACCOUNT_DONE = {'added': 'Account added.', 'role': 'Role changed. That person is signed out and signs in again.',
                'password': 'Password reset. That person is signed out and signs in with the new password.',
                'removed': 'Account removed. That person is signed out.'}


def admin_view(request, error='', done='', status_code=200):
    audit_entries = auth.recent_audit(200)
    entries = []
    for entry in reversed(audit_entries):
        detail = {k: v for k, v in entry.items() if k not in ('at', 'login', 'ip', 'action')}
        entries.append({'at': entry.get('at', ''), 'login': entry.get('login', ''), 'action': entry.get('action', ''),
                        'detail': json.dumps(detail, ensure_ascii=False) if detail else '', 'ip': entry.get('ip', '')})
    accounts = [{'login': login, 'role': a['role'], 'label': auth.ROLE_LABELS[a['role']], 'me': login == request.state.login}
                for login, a in sorted(auth.load_accounts().items(), key=lambda x: (-auth.ROLE_RANK[x[1]['role']], x[0]))]
    return view('pages/admin.html', 'Accounts', '/admin', status_code=status_code, generation=auth.current_generation(),
                entries=entries, accounts=accounts, roles=[(r, auth.ROLE_LABELS[r]) for r in auth.ROLES],
                stored=auth.ACCOUNTS_FILE.exists(), error=error, done=ACCOUNT_DONE.get(done, ''),
                password_min=auth.PASSWORD_MIN)


@app.get('/admin', dependencies=[auth.requires('owner')])
async def admin_page(request: Request, done: str = ''):
    return admin_view(request, done=done)


async def _account_change(request, token, action, change, **detail):
    """Run one account change for an owner: audited, then back to the Accounts page (or the error on it)."""
    check_token(token)
    try:
        change()
    except ValueError as error:
        return admin_view(request, error=str(error), status_code=400)
    auth.audit(f'account_{action}', login=request.state.login, ip=auth.client_ip(request), **detail)
    return RedirectResponse(f'/admin?done={action}', status_code=303)


@app.post('/admin/accounts/add', dependencies=[auth.requires('owner')])
async def account_add(request: Request, token: str = Form(''), login: str = Form(''), role: str = Form(''),
                      password: str = Form(''), again: str = Form('')):
    account = login.strip().lower()
    return await _account_change(request, token, 'added', lambda: auth.add_account(account, role, password, again),
                                 account=account, role=role)


@app.post('/admin/accounts/role', dependencies=[auth.requires('owner')])
async def account_role(request: Request, token: str = Form(''), login: str = Form(''), role: str = Form('')):
    return await _account_change(request, token, 'role', lambda: auth.set_role(login, role), account=login, role=role)


@app.post('/admin/accounts/password', dependencies=[auth.requires('owner')])
async def account_password(request: Request, token: str = Form(''), login: str = Form(''),
                           password: str = Form(''), again: str = Form('')):
    return await _account_change(request, token, 'password', lambda: auth.set_password(login, password, again),
                                 account=login)


@app.post('/admin/accounts/remove', dependencies=[auth.requires('owner')])
async def account_remove(request: Request, token: str = Form(''), login: str = Form('')):
    return await _account_change(request, token, 'removed', lambda: auth.remove_account(login), account=login)


@app.get('/account/password')
async def own_password_page(request: Request, done: str = ''):
    return view('pages/own_password.html', 'Change password', '', error='', done=done == 'yes',
                password_min=auth.PASSWORD_MIN)


@app.post('/account/password')
async def own_password(request: Request, token: str = Form(''), current: str = Form(''), password: str = Form(''),
                       again: str = Form('')):
    """Anyone signed in changes their own password; their other sessions end, this one carries on."""
    check_token(token)
    ip, login = auth.client_ip(request), request.state.login
    if not auth.rate_limit_allowed(ip):
        return view('pages/own_password.html', 'Change password', '', status_code=429,
                    error='Too many attempts. Try again in a minute.', done=False, password_min=auth.PASSWORD_MIN)
    error = ''
    if not auth.check_password(auth.read_config(), login, current):
        auth.rate_limit_record(ip, success=False)
        error = 'Your current password is not right.'
    else:
        try:
            auth.set_password(login, password, again)
        except ValueError as problem:
            error = str(problem)
    if error:
        return view('pages/own_password.html', 'Change password', '', status_code=400, error=error, done=False,
                    password_min=auth.PASSWORD_MIN)
    auth.audit('own_password_changed', login=login, ip=ip)
    response = RedirectResponse('/account/password?done=yes', status_code=303)
    cfg = auth.read_config()
    response.set_cookie(auth.SESSION_COOKIE, auth.sign_cookie(cfg, login, auth.current_generation()),
                        max_age=auth.SESSION_SECONDS, httponly=True, secure=_is_https(request), samesite='lax', path='/')
    return response


@app.post('/admin/invalidate-sessions', dependencies=[auth.requires('owner')])
async def admin_invalidate(request: Request, token: str = Form('')):
    check_token(token)
    previous = auth.current_generation()
    new_generation = auth.bump_generation()
    auth.audit('invalidate_sessions', login=request.state.login, ip=auth.client_ip(request),
               from_gen=previous, to_gen=new_generation)
    response = RedirectResponse('/login', status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE, path='/')
    return response


def main():
    import uvicorn
    global PORT
    if '--port' in sys.argv:  # e.g. run a branch's dashboard next to the main one: --port 8103
        PORT = int(sys.argv[sys.argv.index('--port') + 1])
    # In a container, listen on all of the container's interfaces (--container). The compose file
    # publishes the port on the server's 127.0.0.1 only.
    bind = '0.0.0.0' if '--container' in sys.argv else HOST
    if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
        sys.stdout.reconfigure(encoding='utf-8')
    print(f'Dashboard: http://{HOST}:{PORT}  (Ctrl+C to stop)'
          + ('' if EDITING else '  · knowledge, flow and scenario editing off'), flush=True)
    if '--no-browser' not in sys.argv and '--container' not in sys.argv:
        webbrowser.open(f'http://{HOST}:{PORT}')
    uvicorn.run(app, host=bind, port=PORT, log_level='warning')


if __name__ == '__main__':
    main()
