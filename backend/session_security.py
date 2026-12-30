"""
Per-Tab Token & Session Security Module for FYP Management System.

Provides RFC 7519 HS256 JWT generation/verification and strict
`Authorization: Bearer <token>` extraction so every browser tab maintains
an independent authenticated session without sharing auth cookies.
"""

import base64
import datetime
import hashlib
import hmac
import json
import os
import time
from flask import g, request

# Session lifetime defaults (sliding on activity up to configured expiry)
TAB_SESSION_DEFAULT_HOURS = int(os.environ.get('TAB_SESSION_LIFETIME_HOURS', '8'))
TAB_SESSION_REMEMBER_HOURS = int(os.environ.get('TAB_SESSION_REMEMBER_HOURS', '168'))  # 7 days
TAB_SESSION_IDLE_MINUTES = int(os.environ.get('TAB_SESSION_IDLE_MINUTES', '60'))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _b64url_decode(encoded: str) -> bytes:
    padding = '=' * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def encode_auth_token(payload: dict, secret_key: str) -> str:
    """Create a signed HS256 JWT for a per-tab authenticated session."""
    if not secret_key:
        raise ValueError('SECRET_KEY is required to sign auth tokens')
    header = {'alg': 'HS256', 'typ': 'JWT'}
    header_b64 = _b64url_encode(json.dumps(header, separators=(',', ':'), sort_keys=True).encode('utf-8'))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8'))
    signing_input = f'{header_b64}.{payload_b64}'.encode('ascii')
    signature = hmac.new(secret_key.encode('utf-8'), signing_input, hashlib.sha256).digest()
    sig_b64 = _b64url_encode(signature)
    return f'{header_b64}.{payload_b64}.{sig_b64}'


def decode_auth_token(token: str, secret_key: str):
    """Verify an HS256 JWT signature and expiration. Returns payload dict or None."""
    if not token or not isinstance(token, str) or not secret_key:
        return None
    parts = token.split('.')
    if len(parts) != 3:
        return None

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode('utf-8'))
        if header.get('alg') != 'HS256':
            return None

        signing_input = f'{header_b64}.{payload_b64}'.encode('ascii')
        expected_sig = hmac.new(secret_key.encode('utf-8'), signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None

        payload = json.loads(_b64url_decode(payload_b64).decode('utf-8'))
        if not isinstance(payload, dict):
            return None

        exp = payload.get('exp')
        if exp is None or int(time.time()) >= int(exp):
            return None

        return payload
    except Exception:
        return None


def extract_bearer_token(req=None):
    """
    Strictly extract Bearer token from the Authorization header.
    Returns the raw token string or None.
    """
    req = req or request
    auth_header = req.headers.get('Authorization', '')
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        return None
    token = parts[1].strip()
    return token or None


def configure_session_security(app):
    """Configure non-auth Flask session cookie settings (used only for CSRF/flash)."""
    app.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(hours=TAB_SESSION_DEFAULT_HOURS)
    app.config['SESSION_REFRESH_EACH_REQUEST'] = False
    app.config['SESSION_COOKIE_NAME'] = 'fyp_csrf_session'
    return app


def validate_session():
    """Validate that the active per-tab session on `g.tab_session` is unexpired and unrevoked."""
    tab_session = getattr(g, 'tab_session', None)
    if tab_session is None:
        return False
    if tab_session.revoked:
        return False
    if tab_session.expires_at <= datetime.datetime.utcnow():
        return False
    return True


def invalidate_session():
    """Revoke only the active per-tab session without disturbing other tabs."""
    tab_session = getattr(g, 'tab_session', None)
    if tab_session is not None:
        tab_session.revoked = True
        try:
            from .app import db
        except ImportError:
            from app import db
        db.session.commit()
