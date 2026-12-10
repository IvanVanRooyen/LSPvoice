"""Session authentication, accounts, role enforcement and audit logging for the dashboard.

Accounts live in `accounts.json` in the private folder (the data folder, outside the image), managed by
owners on the dashboard's Accounts page: add, change role, reset password, remove. Each login is a
person or a shared login; its role is one of three levels:
  owner   everything: settings, test runs and reviews (they cost money), editing, accounts
  admin   everything a viewer can, plus triage issues, review a single call, make test scenarios
  viewer  read every page except the technical documents
Passwords are stored only as PBKDF2 hashes. Until `accounts.json` exists, the accounts come from
`DASHBOARD_ACCOUNTS` in `.env` (`login:role:password`, comma-separated); the dashboard copies them into
`accounts.json` when it starts (seed_accounts), after which `.env` no longer lists the accounts.
A locked-out owner is recovered on the server: `python auth.py --set-password <login> [--role owner]`.
Account names never go in the repository. The session cookie is signed with `DASHBOARD_SESSION_SECRET`
and carries a generation number read from a file in the private folder: bumping the file (an owner
action) invalidates every live cookie; a password reset invalidates that account's cookies.
Host headers are checked against `DASHBOARD_HOSTS` (comma-separated, exact match).

The audit log and the generation file live in the private folder with the other owner-only
state, so they're kept with the call records that reference them.
"""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from typing import Optional

from fastapi import Depends, HTTPException, Request

ROLES = ('owner', 'admin', 'viewer')
ROLE_RANK = {'viewer': 0, 'admin': 1, 'owner': 2}
ROLE_LABELS = {'owner': 'Owner', 'admin': 'Admin', 'viewer': 'Viewer'}
LOGIN_PATTERN = re.compile(r'[a-z0-9][a-z0-9._-]{0,31}')
LEGACY_PASSWORD_VARS = ('DASHBOARD_PASSWORD_ADMIN', 'DASHBOARD_PASSWORD_REVIEWER', 'DASHBOARD_PASSWORD_READER')

SESSION_COOKIE = 'lspvoice_session'
SESSION_SECONDS = 8 * 3600
LOGIN_WINDOW_SECONDS = 60
LOGIN_MAX_FAILURES = 5

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mock-backend'))
from private_files import PRIVATE_DIR as _PRIVATE_DIR, restrict  # noqa: E402  (same folder as the other private files)

# Tests patch these to point into a temp folder.
AUDIT_LOG = _PRIVATE_DIR / 'audit.jsonl'
SESSION_GEN = _PRIVATE_DIR / 'session_generation'
ACCOUNTS_FILE = _PRIVATE_DIR / 'accounts.json'
PASSWORD_MIN = 12

# IP -> [first_seen_monotonic, failures, locked_until_monotonic]; cleared on success.
LOGIN_ATTEMPTS: dict = {}


class AuthConfig:
    def __init__(self, secret: bytes, accounts: dict, allowed_hosts: set):
        self.secret = secret
        self.accounts = accounts  # login -> {'role': ..., 'password': ...}
        self.allowed_hosts = allowed_hosts

    def role_of(self, login: str) -> str:
        """The account's role, or '' for a login that doesn't exist (for example one removed from .env)."""
        account = self.accounts.get(login or '')
        return account['role'] if account else ''


def parse_accounts(value: str) -> dict:
    """`login:role:password,...` -> {login: {'role', 'password'}}. Raises ValueError with what is wrong."""
    accounts = {}
    for entry in (part.strip() for part in value.split(',')):
        if not entry:
            continue
        login, _, rest = entry.partition(':')
        role, _, password = rest.partition(':')
        login, role = login.strip().lower(), role.strip().lower()
        if not LOGIN_PATTERN.fullmatch(login):
            raise ValueError(f'DASHBOARD_ACCOUNTS: "{login}" is not a valid login (lowercase letters, digits, . _ -)')
        if role not in ROLES:
            raise ValueError(f'DASHBOARD_ACCOUNTS: {login} has role "{role}"; use one of {", ".join(ROLES)}')
        if not password:
            raise ValueError(f'DASHBOARD_ACCOUNTS: {login} has no password')
        if login in accounts:
            raise ValueError(f'DASHBOARD_ACCOUNTS: {login} is listed twice')
        accounts[login] = {'role': role, 'password': password}
    if not accounts:
        raise ValueError('DASHBOARD_ACCOUNTS must list at least one login:role:password')
    if not any(a['role'] == 'owner' for a in accounts.values()):
        raise ValueError('DASHBOARD_ACCOUNTS needs at least one owner account')
    return accounts


def _env_accounts() -> dict:
    value = os.environ.get('DASHBOARD_ACCOUNTS', '')
    if not value.strip():
        legacy = [name for name in LEGACY_PASSWORD_VARS if os.environ.get(name)]
        raise ValueError('No dashboard accounts: set DASHBOARD_ACCOUNTS for the first start (login:role:password, '
                         'comma-separated; roles owner, admin, viewer), or create an owner on the server with '
                         'python auth.py --set-password <login> --role owner'
                         + (f'; {", ".join(legacy)} are no longer used' if legacy else ''))
    return parse_accounts(value)


def load_accounts() -> dict:
    """login -> {'role', 'password', 'changed'}: from accounts.json once it exists, else from DASHBOARD_ACCOUNTS.
    'changed' is when the password or role last changed (epoch seconds): older sessions of it are refused."""
    if not ACCOUNTS_FILE.exists():
        return {login: {**a, 'changed': 0} for login, a in _env_accounts().items()}
    try:
        stored = json.loads(ACCOUNTS_FILE.read_text(encoding='utf-8')).get('accounts', {})
    except (OSError, ValueError, AttributeError) as error:
        raise ValueError(f'accounts.json in the private folder could not be read ({type(error).__name__})')
    accounts = {}
    for login, account in stored.items():
        if (not LOGIN_PATTERN.fullmatch(str(login)) or not isinstance(account, dict) or account.get('role') not in ROLES
                or not str(account.get('password', '')).startswith(HASH_PREFIX + '.')):
            raise ValueError(f'accounts.json: the entry for "{login}" is not valid')
        accounts[login] = {'role': account['role'], 'password': account['password'], 'changed': int(account.get('changed', 0))}
    if not any(a['role'] == 'owner' for a in accounts.values()):
        raise ValueError('accounts.json has no owner: create one on the server with '
                         'python auth.py --set-password <login> --role owner')
    return accounts


def save_accounts(accounts: dict) -> None:
    """Write accounts.json atomically, owner-only. Only hashes are stored: a plain password (one still from
    .env, on the first change made before the dashboard seeded the file) is hashed on the way."""
    def stored(password):
        return password if password.startswith(HASH_PREFIX + '.') else hash_password(password)
    ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    body = {'accounts': {login: {'role': a['role'], 'password': stored(a['password']), 'changed': int(a.get('changed', 0))}
                         for login, a in sorted(accounts.items())}}
    temp = ACCOUNTS_FILE.with_name(ACCOUNTS_FILE.name + '.tmp')
    temp.write_text(json.dumps(body, indent=2) + '\n', encoding='utf-8')
    _owner_only(temp)
    os.replace(temp, ACCOUNTS_FILE)


def seed_accounts() -> bool:
    """First start on this version: copy the .env accounts into accounts.json, with every password hashed
    (a password stays the same; only how it is stored changes). True when it wrote the file."""
    if ACCOUNTS_FILE.exists() or not os.environ.get('DASHBOARD_ACCOUNTS', '').strip():
        return False
    accounts = {login: {'role': a['role'], 'changed': 0,
                        'password': a['password'] if a['password'].startswith(HASH_PREFIX + '.') else hash_password(a['password'])}
                for login, a in _env_accounts().items()}
    save_accounts(accounts)
    audit('accounts_seeded', count=len(accounts))
    return True


def _check_new_password(password: str, again: str) -> None:
    if password != again:
        raise ValueError('The two passwords differ.')
    if len(password) < PASSWORD_MIN:
        raise ValueError(f'Passwords need at least {PASSWORD_MIN} characters.')


def _owners_left(accounts: dict, without: str) -> int:
    return sum(a['role'] == 'owner' for login, a in accounts.items() if login != without)


def add_account(login: str, role: str, password: str, again: str) -> None:
    login = (login or '').strip().lower()
    if not LOGIN_PATTERN.fullmatch(login):
        raise ValueError('Usernames are lowercase letters, digits, dots, dashes and underscores (up to 32).')
    if role not in ROLES:
        raise ValueError('Choose a role.')
    accounts = load_accounts()
    if login in accounts:
        raise ValueError(f'{login} already has an account.')
    _check_new_password(password, again)
    accounts[login] = {'role': role, 'password': hash_password(password), 'changed': int(time.time())}
    save_accounts(accounts)


def set_role(login: str, role: str) -> None:
    accounts = load_accounts()
    if login not in accounts or role not in ROLES:
        raise ValueError('No such account or role.')
    if accounts[login]['role'] == 'owner' and role != 'owner' and not _owners_left(accounts, login):
        raise ValueError(f'{login} is the only owner: make someone else an owner first.')
    accounts[login] = {**accounts[login], 'role': role, 'changed': int(time.time())}
    save_accounts(accounts)


def set_password(login: str, password: str, again: str) -> None:
    """A new password for an account; its existing sessions end (an owner's reset, or the person's own change)."""
    accounts = load_accounts()
    if login not in accounts:
        raise ValueError('No such account.')
    _check_new_password(password, again)
    accounts[login] = {**accounts[login], 'password': hash_password(password), 'changed': int(time.time())}
    save_accounts(accounts)


def remove_account(login: str) -> None:
    accounts = load_accounts()
    if login not in accounts:
        raise ValueError('No such account.')
    if accounts[login]['role'] == 'owner' and not _owners_left(accounts, login):
        raise ValueError(f'{login} is the only owner and can\'t be removed.')
    del accounts[login]
    save_accounts(accounts)


def read_config() -> AuthConfig:
    """Load the auth config (accounts, secret, hosts). Raises ValueError if anything is missing."""
    secret = os.environ.get('DASHBOARD_SESSION_SECRET', '').encode('utf-8')
    if len(secret) < 16:
        raise ValueError('DASHBOARD_SESSION_SECRET must be at least 16 bytes')
    accounts = load_accounts()
    hosts = {h.strip() for h in os.environ.get('DASHBOARD_HOSTS', '').split(',') if h.strip()}
    if not hosts:
        raise ValueError('DASHBOARD_HOSTS must be set (comma-separated list of allowed Host headers)')
    return AuthConfig(secret=secret, accounts=accounts, allowed_hosts=hosts)


# ---- Session cookie: base64url(payload JSON) + "." + base64url(HMAC-SHA256) -----------------

def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(data: str) -> bytes:
    pad = '=' * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def sign_cookie(cfg: AuthConfig, login: str, generation: int, now: Optional[int] = None) -> str:
    now = int(time.time() if now is None else now)
    payload = json.dumps({'login': login, 'iat': now, 'exp': now + SESSION_SECONDS, 'gen': int(generation)},
                         separators=(',', ':'), sort_keys=True).encode('utf-8')
    sig = hmac.new(cfg.secret, payload, hashlib.sha256).digest()
    return _b64url_encode(payload) + '.' + _b64url_encode(sig)


def read_cookie(cfg: AuthConfig, value: str, generation: int, now: Optional[float] = None) -> Optional[str]:
    """Return the login name when the cookie is valid for this generation and not expired, else None."""
    if not value or '.' not in value:
        return None
    try:
        encoded_payload, encoded_sig = value.split('.', 1)
        payload = _b64url_decode(encoded_payload)
        sig = _b64url_decode(encoded_sig)
    except (ValueError, base64.binascii.Error):
        return None
    expected = hmac.new(cfg.secret, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    if int(data.get('gen', -1)) != int(generation):
        return None
    now = int(time.time() if now is None else now)
    if int(data.get('exp', 0)) <= now:
        return None
    login = data.get('login')
    if not isinstance(login, str) or login not in cfg.accounts:  # e.g. an account since removed
        return None
    if int(data.get('iat', 0)) < int(cfg.accounts[login].get('changed', 0)):  # signed in before a reset or role change
        return None
    return login


# ---- Password check ------------------------------------------------------------------------

HASH_PREFIX = 'pbkdf2-sha256'
HASH_ITERATIONS = 600_000


def hash_password(password: str, iterations: int = HASH_ITERATIONS, salt: Optional[bytes] = None) -> str:
    """A password hash for DASHBOARD_ACCOUNTS: pbkdf2-sha256.<iterations>.<salt>.<hash>, base64url."""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
    return f'{HASH_PREFIX}.{iterations}.{_b64url_encode(salt)}.{_b64url_encode(digest)}'


def check_password(cfg: AuthConfig, login: str, password: str) -> bool:
    expected = (cfg.accounts.get(login) or {}).get('password', '')
    if not expected or not password:
        return False
    if expected.startswith(HASH_PREFIX + '.'):
        try:
            _, iterations, salt, digest = expected.split('.')
            actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), _b64url_decode(salt), int(iterations))
            return secrets.compare_digest(actual, _b64url_decode(digest))
        except (ValueError, base64.binascii.Error):
            return False
    return secrets.compare_digest(password.encode('utf-8'), expected.encode('utf-8'))


# ---- Rate limiting (per-IP, in-memory) -----------------------------------------------------

def rate_limit_allowed(ip: str, now: Optional[float] = None) -> bool:
    if not ip:
        return True
    now = time.monotonic() if now is None else now
    row = LOGIN_ATTEMPTS.get(ip)
    if not row:
        return True
    start, count, locked_until = row
    if locked_until > now:
        return False
    if now - start > LOGIN_WINDOW_SECONDS:
        LOGIN_ATTEMPTS.pop(ip, None)
        return True
    return count < LOGIN_MAX_FAILURES


def rate_limit_record(ip: str, success: bool, now: Optional[float] = None) -> None:
    if not ip:
        return
    now = time.monotonic() if now is None else now
    if success:
        LOGIN_ATTEMPTS.pop(ip, None)
        return
    row = LOGIN_ATTEMPTS.get(ip)
    if not row or now - row[0] > LOGIN_WINDOW_SECONDS:
        LOGIN_ATTEMPTS[ip] = [now, 1, 0.0]
        return
    row[1] += 1
    if row[1] >= LOGIN_MAX_FAILURES:
        row[2] = now + LOGIN_WINDOW_SECONDS


def client_ip(request: Request) -> str:
    for header in ('cf-connecting-ip', 'x-forwarded-for'):
        value = request.headers.get(header, '')
        if value:
            return value.split(',')[0].strip()
    return request.client.host if request.client else ''


def _owner_only(path):
    """Owner-only access: 0600, or an owner-only ACL on Windows (where chmod can't do it)."""
    try:
        restrict(path)
    except (OSError, subprocess.CalledProcessError):
        pass


# ---- Session generation (global invalidation) ----------------------------------------------

def current_generation() -> int:
    try:
        return int(SESSION_GEN.read_text(encoding='utf-8').strip())
    except (OSError, ValueError):
        return 1


def bump_generation() -> int:
    new_gen = current_generation() + 1
    SESSION_GEN.parent.mkdir(parents=True, exist_ok=True)
    SESSION_GEN.write_text(str(new_gen), encoding='utf-8')
    _owner_only(SESSION_GEN)
    return new_gen


# ---- Audit log -----------------------------------------------------------------------------

def audit(action: str, *, login: str = '', ip: str = '', **detail) -> None:
    """Append one JSON line to the audit log. Never raises: auditing failures must not block work."""
    entry = {'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'action': action, 'login': login, 'ip': ip, **detail}
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        new = not AUDIT_LOG.exists()
        with open(AUDIT_LOG, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, separators=(',', ':'), ensure_ascii=False) + '\n')
        if new:
            _owner_only(AUDIT_LOG)
    except OSError:
        pass


def recent_audit(limit: int = 200) -> list:
    if not AUDIT_LOG.exists():
        return []
    try:
        lines = AUDIT_LOG.read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# ---- Role check ---------------------------------------------------------------------------

def role_allows(user_role: str, required_role: str) -> bool:
    if required_role not in ROLE_RANK or user_role not in ROLE_RANK:
        return False
    return ROLE_RANK[user_role] >= ROLE_RANK[required_role]


def requires(role: str):
    """FastAPI dependency: 403 if request.state.role isn't at least `role`."""
    async def dep(request: Request):
        current = getattr(request.state, 'role', '')
        if not role_allows(current, role):
            raise HTTPException(403, f'This action needs the {ROLE_LABELS.get(role, role)} role.')
    return Depends(dep)


def _main(argv):
    """python auth.py --set-password <login> [--role owner|admin|viewer]: set (or create) an account in
    accounts.json on the server, e.g. when no owner can sign in. python auth.py --hash: just print a hash."""
    import getpass
    if argv == ['--hash']:
        first = getpass.getpass('Password for the dashboard account (hidden): ')
        if len(first) < PASSWORD_MIN or first != getpass.getpass('Again: '):
            raise SystemExit(f'Not hashed: the two entries differ, or the password is shorter than {PASSWORD_MIN} characters.')
        print(hash_password(first))
        return
    if len(argv) in (2, 4) and argv[0] == '--set-password' and (len(argv) == 2 or argv[2] == '--role'):
        login, role = argv[1].strip().lower(), (argv[3] if len(argv) == 4 else None)
        seed_accounts()
        try:
            accounts = load_accounts() if ACCOUNTS_FILE.exists() else {}
        except ValueError:  # e.g. no owner left: this command is how one is made
            accounts = {}
        password = getpass.getpass(f'New password for {login} (hidden): ')
        again = getpass.getpass('Again: ')
        try:
            if login in accounts:
                set_password(login, password, again)
                if role:
                    set_role(login, role)
            else:
                _check_new_password(password, again)
                if not LOGIN_PATTERN.fullmatch(login) or (role or 'owner') not in ROLES:
                    raise ValueError('Not a valid login or role.')
                stored = json.loads(ACCOUNTS_FILE.read_text(encoding='utf-8')).get('accounts', {}) if ACCOUNTS_FILE.exists() else {}
                stored[login] = {'role': role or 'owner', 'password': hash_password(password), 'changed': int(time.time())}
                save_accounts({k: {**v, 'changed': int(v.get('changed', 0))} for k, v in stored.items()})
        except ValueError as error:
            raise SystemExit(f'Not changed: {error}')
        audit('account_set_on_server', login=login, role=role or '')
        print(f'Saved {login}. It applies to the next sign-in; no restart needed.')
        return
    raise SystemExit('Usage: python auth.py --set-password <login> [--role owner|admin|viewer]  |  python auth.py --hash')


if __name__ == '__main__':
    _main(sys.argv[1:])
