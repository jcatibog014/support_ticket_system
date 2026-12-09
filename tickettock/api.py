"""API keys: how another app (Pen Pal, the AI drafting assistant) reads this desk's
tickets and posts replies a person approved there.

An Admin makes a key in Admin > Connections. The key is shown once; only its
sha256 is stored (like invite links: 32 random bytes need no slow hash). Each key
writes with its own bot account, named after the key, so the conversation and the
history say "Pen Pal replied". A bot is staff (its replies count as the team's) but
never a person: staff lists, round-robin and notices leave it out, and nobody knows
its password. Turning a key off also switches its bot account off.

The endpoints are in views/api.py.
"""
import hashlib
import secrets

from sqlalchemy import select
from werkzeug.security import generate_password_hash

from . import audit
from .dates import utcnow
from .models import AGENT, ApiKey, User

PREFIX = "tt_"
NAME_MAX = 60


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def keys(s, desk):
    """The desk's keys, those still on first, newest first."""
    return s.scalars(select(ApiKey).where(ApiKey.desk_id == desk.id)
                     .order_by(ApiKey.revoked_at.is_not(None), ApiKey.created_at.desc(), ApiKey.id.desc())).all()


def name_problem(name):
    if not name:
        return "Give the key a name, such as the app that will use it."
    if len(name) > NAME_MAX:
        return f"Keep the name under {NAME_MAX} characters."
    return None


def create(s, desk, name, creator, now):
    """A new key and its bot account. Returns (key row, the key in the clear: shown once)."""
    token = PREFIX + secrets.token_urlsafe(32)
    bot = User(desk_id=desk.id, name=name, email=f"api-{secrets.token_hex(8)}@bots.invalid", role=AGENT,
               password_hash=generate_password_hash(secrets.token_urlsafe(32)), is_bot=True, email_updates=False,
               created_at=now)
    s.add(bot)
    s.flush()
    key = ApiKey(desk_id=desk.id, name=name, token_hash=_hash(token), hint=token[:8], user_id=bot.id,
                 created_by_id=creator.id if creator else None, created_at=now)
    key.user = bot
    s.add(key)
    s.flush()
    audit.log(s, desk.id, creator, audit.API_KEY_MADE, now, field="api_key", new=name)
    return key, token


def revoke(s, key, actor, now):
    if key.revoked_at is not None:
        return
    key.revoked_at = now
    key.user.is_active = False
    key.user.session_version += 1
    audit.log(s, key.desk_id, actor, audit.API_KEY_REVOKED, now, field="api_key", old=key.name)


def find(s, token):
    """The working key for this token, or None (unknown, turned off, or its desk's demo ran out)."""
    if not token or not token.startswith(PREFIX) or len(token) > 100:
        return None
    key = s.scalar(select(ApiKey).where(ApiKey.token_hash == _hash(token)))
    if key is None or key.revoked_at is not None or not key.user.is_active:
        return None
    desk = key.user.desk
    if desk.is_demo and desk.demo_expires_at is not None and desk.demo_expires_at <= utcnow():
        return None
    return key
