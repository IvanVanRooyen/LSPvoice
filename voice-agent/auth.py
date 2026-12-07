"""Session authentication, role enforcement and audit logging for the dashboard.

Accounts come from `DASHBOARD_ACCOUNTS`: comma-separated `login:role:password` entries, for example
`alex:owner:<password>,sam:admin:<password>,viewer:viewer:<password>`. Each login is a person or a
shared login; its role is one of three levels:
  owner   everything: settings, test runs and reviews (they cost money), editing, sign everyone out
  admin   everything a viewer can, plus triage issues, review a single call, make test scenarios
  viewer  read every page except the technical documents
Account names live only in `.env` on the server, never in the repository. The session cookie is
signed with `DASHBOARD_SESSION_SECRET` and carries a generation number read from a file in the
private folder: bumping the file (an owner action) invalidates every live cookie.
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


def read_config() -> AuthConfig:
    """Load the auth config from environment variables. Raises ValueError if anything is missing."""
    secret = os.environ.get('DASHBOARD_SESSION_SECRET', '').encode('utf-8')
    if len(secret) < 16:
        raise ValueError('DASHBOARD_SESSION_SECRET must be at least 16 bytes')
    value = os.environ.get('DASHBOARD_ACCOUNTS', '')
    if not value.strip():
        legacy = [name for name in LEGACY_PASSWORD_VARS if os.environ.get(name)]
        raise ValueError('DASHBOARD_ACCOUNTS must be set (login:role:password, comma-separated; roles owner, admin, viewer)'
                         + (f'; {", ".join(legacy)} are no longer used' if legacy else ''))
    accounts = parse_accounts(value)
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
    if not isinstance(login, str) or login not in cfg.accounts:  # e.g. an account since removed from .env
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


if __name__ == '__main__':  # python auth.py --hash: a password hash for DASHBOARD_ACCOUNTS
    if sys.argv[1:] == ['--hash']:
        import getpass
        first = getpass.getpass('Password for the dashboard account (hidden): ')
        if len(first) < 12 or first != getpass.getpass('Again: '):
            raise SystemExit('Not hashed: the two entries differ, or the password is shorter than 12 characters.')
        print(hash_password(first))
    else:
        raise SystemExit('Usage: python auth.py --hash')
