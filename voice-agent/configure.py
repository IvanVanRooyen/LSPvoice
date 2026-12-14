"""LSPvoice's private configuration: Twilio and AI credentials, the public URL and the settings."""
import argparse
from getpass import getpass
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mock-backend'))
from private_files import make_private_dir, private_path, restrict

# lspvoice.json; a private folder set up before the rename (twilio-pilot.json) keeps its file.
_CONFIG_OLD = private_path('twilio-pilot.json')
CONFIG = _CONFIG_OLD if _CONFIG_OLD.exists() and not private_path('lspvoice.json').exists() else private_path('lspvoice.json')
DEFAULT_CLAUDE_MODEL = 'claude-sonnet-5-5'
# Non-secret settings that --set may change, with the values each accepts (None = free text).
SETTINGS = {
    'anthropic_model': None,
    'effort': {'low', 'medium', 'high', 'xhigh', 'max'},
    'thinking': {'adaptive', 'between_tools'},
    'tickets': {'dry_run', 'live', 'off'},
    'sms': {'dry_run', 'live', 'off'},  # texting the website link (send_link flow)
    'queue': {'on', 'off'},  # callers wait in a queue when every line is taken (call_queue.py)
    'display_timezone': None,  # dashboard times are shown in this zone (Australia/Brisbane); empty = the server's
    'max_calls': None,  # calls taken at once (1-20; default app.MAX_CALLS); lower it to test the queue
    'transcripts': {'on', 'off'},
    'call_reference': {'on', 'off'},
    'staff_feedback': {'on', 'off'},
    'flows': {'on', 'off'},
    'served_hospitals': None,  # inventory hospital codes, comma-separated (RNS), or all
    'terminal': {'lspc15mf', 'ask'},  # every screen is this model, or work it out from the caller
    'say_voice': None,
    'ticket_subject_prefix': None,
    # Transfer to the support line when a caller explicitly asks for a person (CEO, 13 Dec 2026).
    'transfer': {'on', 'off'},
    'transfer_number': None,  # an Australian number (normalised to +61...); kept here, never in the repository
    'transfer_hours': {'business', 'always'},  # business = 8:30 am to 5 pm Brisbane time, Monday to Friday
    'transfer_ring_seconds': None,  # how long the support line rings before the caller gets a callback (10-60)
    'transfer_whisper': {'on', 'off'},  # a short summary played to the staff member before connecting
    'transfer_caller_id': {'caller', 'ours'},  # the number the support phone shows
    'voice': None, 'ttsProvider': {'ElevenLabs', 'Google', 'Amazon'}, 'language': None, 'hints': None,
    'echoPromptFiltering': {'true', 'false'}, 'welcomeGreetingInterruptible': {'none', 'dtmf', 'speech', 'any'},
    'interruptSensitivity': {'high', 'medium', 'low'}, 'ignoreBackchannel': {'true', 'false'},
    'turnDetection': {'true', 'false'}, 'speechTimeout': None, 'turnMinSilence': None, 'eotThreshold': None,
}


# Twilio ConversationRelay's documented ranges: a value outside them would make the call fail to start.
RANGES = {'speechTimeout': (600, 5000, int, {'auto'}), 'turnMinSilence': (100, 2000, int, set()),
          'eotThreshold': (0.5, 0.9, float, set()),
          'max_calls': (1, 20, int, set()),  # ours, not Twilio's: calls taken at once
          'transfer_ring_seconds': (10, 60, int, set())}


def au_number(value):
    """An Australian phone number as +61 and 9 digits (0x xxxx xxxx, +61 x xxxx xxxx, spaces allowed), else None."""
    digits = ''.join(ch for ch in str(value) if ch.isdigit() or ch == '+')
    if digits.startswith('+61') and len(digits) == 12 and digits[3] != '0':
        return digits
    if digits.startswith('0') and len(digits) == 10 and digits[1] != '0':
        return '+61' + digits[1:]
    return None


def check_range(key, value):
    low, high, kind, words = RANGES[key]
    if value in words:
        return
    try:
        number = kind(value)
    except ValueError:
        number = None
    if number is None or not low <= number <= high:
        raise ValueError(f'{key} must be ' + ' or '.join([*sorted(words), f'a number from {low} to {high}']))


def apply_setting(config, pair):
    key, sep, value = pair.partition('=')
    key, value = key.strip(), value.strip()
    if not sep or key not in SETTINGS:
        raise ValueError('Use --set KEY=VALUE with one of: ' + ', '.join(SETTINGS))
    allowed = SETTINGS[key]
    if allowed is not None and value not in allowed:
        raise ValueError(f'{key} must be one of: ' + ', '.join(sorted(allowed)))
    if key in RANGES:
        check_range(key, value)
    if key == 'display_timezone':
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('display_timezone must be a time zone name such as Australia/Brisbane or Australia/Sydney')
    if key == 'transfer_number':
        number = au_number(value)
        if not number:
            raise ValueError('transfer_number must be an Australian phone number, for example 07 5550 1234 or 0491 570 156')
        value = number
    config[key] = value
    print(f'{key} set to {value!r}.')


def save_config(config, path=None):
    """Write the private config atomically, readable by the current user only."""
    path = Path(path or CONFIG)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Refusing symlink configuration')
    make_private_dir(path.parent)
    temp = path.with_suffix('.json.new')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
        restrict(temp)
        json.dump(config, stream, indent=2)
        stream.write('\n')
    os.replace(temp, path)


def validate_url(value):
    url = urlsplit(value)
    if (url.scheme != 'https' or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.path not in ('', '/') or url.port not in (None,443)):
        raise ValueError('Use the public HTTPS base URL only, without a path/query/credentials.')
    return value.rstrip('/')


PUBLIC_URL_ENV = 'VOICE_PUBLIC_URL'


def public_base(config):
    """The public HTTPS address Twilio calls. VOICE_PUBLIC_URL in .env when set: production's address is
    engineering's, set once with the rest of the server's settings (10 Dec 2026). Otherwise the address
    saved with --public-url in the private config (the staff-testing server, a PC run)."""
    from_env = os.environ.get(PUBLIC_URL_ENV, '').strip()
    return validate_url(from_env) if from_env else (config.get('public_base') or '')


SERVICE = 'lspvoice'  # what /health reports, to recognise our own agent


class _EdgeConnection(http.client.HTTPSConnection):
    """HTTPS to a chosen Cloudflare edge IP, with TLS and Host for the tunnel's own name."""
    def __init__(self, ip, host):
        super().__init__(host, 443, timeout=8, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self.ip, 443), self.timeout),
                                              server_hostname=self.host)


def _health_via_edge(host):
    """Reach a new trycloudflare.com tunnel without resolving its name on this PC.

    Windows remembers a failed lookup for several minutes, and a brand-new tunnel name
    fails its first lookup, so a normal check can keep failing after the tunnel is up.
    Cloudflare's edge routes by name, so connecting to the edge IPs of trycloudflare.com
    itself (with full certificate checks for the tunnel's name) reaches the same tunnel.
    """
    if not host.endswith('.trycloudflare.com'):
        return False
    for ip in sorted({a[4][0] for a in socket.getaddrinfo('trycloudflare.com', 443, type=socket.SOCK_STREAM)})[:2]:
        connection = _EdgeConnection(ip, host)
        try:
            connection.request('GET', '/health', headers={'Host': host})
            response = connection.getresponse()
            if response.status == 200 and json.loads(response.read()).get('service') == SERVICE:
                return True
        finally:
            connection.close()
    return False


def wait_until_public(base, seconds=180):
    """Only route calls to a tunnel that is already serving this pilot."""
    deadline = time.monotonic() + seconds
    host = urlsplit(base).hostname
    while True:
        try:
            with urlopen(Request(base + '/health', headers={'User-Agent': 'lspvoice-configure'}), timeout=5) as response:
                if json.load(response).get('service') == SERVICE:
                    return
        except (OSError, ValueError):
            pass
        try:
            if _health_via_edge(host):
                return
        except (OSError, ValueError, http.client.HTTPException):
            pass
        if time.monotonic() > deadline:
            raise ValueError(f'{base}/health is not reachable; the number was left unchanged.')
        time.sleep(3)


class NumberProtected(ValueError):
    """The number routes to a fixed address (e.g. the server) and this run would move it to a quick tunnel."""


def _quick_tunnel(url):
    return (urlsplit(url or '').hostname or '').endswith('.trycloudflare.com')


def point_number(config, client=None, force=False):
    """Set the pilot number's own Voice webhook to this run's /voice URL, then read it back.

    A number routed to a fixed address (the server) is never moved to a temporary quick tunnel
    unless force is set, so starting run.ps1 on a PC cannot take calls away from the server."""
    if not config.get('public_base'):
        raise ValueError('No public URL saved yet; run with --public-url first.')
    wait_until_public(config['public_base'])
    if client is None:
        from twilio.rest import Client
        client = Client(config['account_sid'], config['auth_token'])
    numbers = client.incoming_phone_numbers.list(limit=50)
    if config.get('number_sid'):
        numbers = [n for n in numbers if n.sid == config['number_sid']]
    if len(numbers) != 1:
        raise ValueError('Expected exactly one pilot number on the account; set "number_sid" in the private config.')
    number = numbers[0]
    if number.voice_application_sid:
        raise ValueError('This number is routed through a TwiML App, which overrides its webhook; '
                         'change routing in the Twilio Console instead.')
    url = config['public_base'] + '/voice'
    if (not force and number.voice_url and number.voice_url != url
            and _quick_tunnel(url) and not _quick_tunnel(number.voice_url)):
        raise NumberProtected(f'the number routes to a fixed address ({urlsplit(number.voice_url).hostname}), probably the '
                              'server. Left unchanged. To take it back for this run: configure.py --update-number --force')
    updated = client.incoming_phone_numbers(number.sid).update(voice_url=url, voice_method='POST')
    if (updated.voice_url, updated.voice_method) != (url, 'POST'):
        raise ValueError('Twilio did not confirm the new webhook; check the number in the Console.')
    config['number_sid'] = number.sid  # pin the number for later runs
    print(f'Number ending {number.phone_number[-4:]} now routes calls to {url} (was {number.voice_url}).')


def set_fallback(config, url, client=None):
    """Set the number's fallback (Twilio: "Primary handler fails") to url and read it back.

    Twilio fetches the fallback when /voice errors or doesn't answer in time, e.g. while the agent
    restarts or the host is down. Point it at a TwiML Bin hosted by Twilio (deploy/twilio-fallback.xml),
    so it still works when our server doesn't."""
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password:
        raise ValueError('Use an https URL for the fallback (for example the TwiML Bin URL from the Twilio Console).')
    if client is None:
        from twilio.rest import Client
        client = Client(config['account_sid'], config['auth_token'])
    numbers = client.incoming_phone_numbers.list(limit=50)
    if config.get('number_sid'):
        numbers = [n for n in numbers if n.sid == config['number_sid']]
    if len(numbers) != 1:
        raise ValueError('Expected exactly one pilot number on the account; set "number_sid" in the private config.')
    number = numbers[0]
    if url.startswith(config.get('public_base') or '\0'):
        raise ValueError('The fallback must not be on our own server: it is used when the server is down.')
    updated = client.incoming_phone_numbers(number.sid).update(voice_fallback_url=url, voice_fallback_method='POST')
    if (updated.voice_fallback_url, updated.voice_fallback_method) != (url, 'POST'):
        raise ValueError('Twilio did not confirm the fallback; check the number in the Console.')
    config['number_sid'] = number.sid
    config['fallback_url'] = url
    print(f'Number ending {number.phone_number[-4:]} now falls back to {url} when the agent does not answer.')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--public-url', help='Update only the public tunnel base URL')
    modes.add_argument('--update-number', action='store_true',
                       help="Point the Twilio number's Voice webhook at the saved public URL (after a health check)")
    modes.add_argument('--use-claude', action='store_true',
                       help='Answer calls with Claude: privately add/replace the Anthropic API key and model')
    modes.add_argument('--use-openai', action='store_true', help='Answer calls with OpenAI again')
    modes.add_argument('--set', action='append', metavar='KEY=VALUE',
                       help='Change a non-secret setting (repeatable): ' + ', '.join(SETTINGS))
    modes.add_argument('--fallback-url', metavar='URL',
                       help="Set the Twilio number's fallback (used when the agent is down) to a TwiML Bin URL")
    parser.add_argument('--force', action='store_true',
                        help='With --update-number: move the number even from a fixed address to a quick tunnel')
    args = parser.parse_args()
    if CONFIG.is_symlink() or CONFIG.parent.is_symlink():
        raise ValueError('Refusing symlink configuration')
    if args.public_url or args.use_claude or args.use_openai or args.update_number or args.set or args.fallback_url:
        config = json.loads(CONFIG.read_text(encoding='utf-8'))
        if os.environ.get(PUBLIC_URL_ENV, '').strip():
            config['public_base'] = public_base(config)  # .env's address is the one in use: keep the file in step
    if args.public_url and os.environ.get(PUBLIC_URL_ENV, '').strip():
        raise ValueError(f'The public address comes from {PUBLIC_URL_ENV} in .env on this server; change it there '
                         'and restart the agent.')
    if args.set:
        for pair in args.set:
            apply_setting(config, pair)
    elif args.update_number:
        point_number(config, force=args.force)
    elif args.fallback_url:
        set_fallback(config, args.fallback_url)
    elif args.public_url:
        config['public_base'] = validate_url(args.public_url)
    elif args.use_claude:
        print('This saves the key only. No call or paid API request is made.')
        key = getpass('Anthropic API key from the company Claude Console (hidden): ').strip()
        if not key.startswith('sk-ant-'):
            raise ValueError('Enter an Anthropic API key (it starts with sk-ant-).')
        config.update(provider='anthropic', anthropic_api_key=key,
                      anthropic_model=input(f'Claude model [{DEFAULT_CLAUDE_MODEL}]: ').strip() or DEFAULT_CLAUDE_MODEL,
                      effort=input('Effort, low keeps replies quick [low]: ').strip() or 'low')
    elif args.use_openai:
        if not config.get('openai_api_key'):
            raise ValueError('No OpenAI key saved; run a fresh setup instead.')
        config['provider'] = 'openai'
    else:
        if CONFIG.exists():
            raise ValueError('Configuration exists; use --public-url to set its tunnel URL.')
        print('This saves credentials only. No account, purchase, call or paid API request is made.')
        config = {'account_sid': getpass('Twilio Account SID (hidden): ').strip(),
                  'auth_token': getpass('Twilio Auth Token (hidden): ').strip(),
                  'openai_api_key': getpass('OpenAI API key (hidden): ').strip(),
                  'model': input('OpenAI text model [gpt-6.1-terra]: ').strip() or 'gpt-6.1-terra',
                  'public_base': ''}
        if not config['account_sid'].startswith('AC') or not config['auth_token'] or not config['openai_api_key']:
            raise ValueError('Enter the real Twilio Account SID/auth token and OpenAI API key privately.')
    save_config(config)
    print('Private configuration saved outside the repository.')
    print('Calls are answered by:', 'Claude ' + config['anthropic_model'] if config.get('provider') == 'anthropic'
          else 'OpenAI ' + config['model'])
    if config['public_base']:
        print('Twilio incoming-call webhook (POST):', config['public_base'] + '/voice')


if __name__ == '__main__':
    try:
        main()
    except NumberProtected as error:
        print('Number not moved:', error)
        raise SystemExit(3)  # run.ps1 reads 3 as "the server has the number"
    except (OSError, ValueError, EOFError, KeyboardInterrupt) as error:
        if '--update-number' in sys.argv:
            print('Number update stopped:', error)
        elif '--set' in sys.argv:
            print('Setting not changed:', error)
        else:
            print('Setup stopped. Check the private inputs; no call or API request was made.')
        raise SystemExit(1)
    except Exception as error:  # e.g. TwilioRestException: report without a traceback full of request data
        print('Twilio request failed:', type(error).__name__, getattr(error, 'msg', '') or getattr(error, 'status', ''))
        raise SystemExit(1)
