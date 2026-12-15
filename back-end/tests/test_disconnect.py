"""Removed Spotify access: noticing it (invalid_grant), clearing it on reconnect, and the cron
deleting accounts left disconnected (Spotify's Developer Terms: within 5 days)."""
import asyncio
from datetime import timedelta

import httpx
import pytest
from fastapi import HTTPException

from rest_api.clock import utcnow
from rest_api.database.models import RotationDB, UserDB
from rest_api.services import auth_service
from rest_api.services.auth_service import AuthService, SpotifyRevokedError
from rest_api.services.db import user_service


@pytest.fixture
def token_endpoint(monkeypatch):
    """Answers Spotify's token endpoint with whatever the test sets in `reply`."""
    state = {"reply": httpx.Response(200, json={"access_token": "new", "expires_in": 3600}), "calls": 0}
    real_client = httpx.AsyncClient

    def handler(request):
        state["calls"] += 1
        return state["reply"]

    monkeypatch.setattr(auth_service.httpx, "AsyncClient",
                        lambda *a, **kw: real_client(transport=httpx.MockTransport(handler)))
    return state


def _expire(db, user):
    user.token_expires_at = utcnow() - timedelta(minutes=1)
    db.commit()


def test_invalid_grant_marks_the_account_and_a_refresh_clears_it(db, user, token_endpoint):
    _expire(db, user)
    token_endpoint["reply"] = httpx.Response(400, json={"error": "invalid_grant"})
    with pytest.raises(SpotifyRevokedError):
        asyncio.run(AuthService.ensure_valid_spotify_token(user, db))
    first = user.spotify_revoked_at
    assert first is not None
    # A second failure keeps the first time (the grace period counts from it)
    with pytest.raises(SpotifyRevokedError):
        asyncio.run(AuthService.ensure_valid_spotify_token(user, db))
    assert user.spotify_revoked_at == first
    token_endpoint["reply"] = httpx.Response(200, json={"access_token": "new", "expires_in": 3600})
    assert asyncio.run(AuthService.ensure_valid_spotify_token(user, db)) == "new"
    assert user.spotify_revoked_at is None


def test_other_refresh_failures_dont_mark_the_account(db, user, token_endpoint):
    _expire(db, user)
    for reply in (httpx.Response(400, json={"error": "invalid_client"}), httpx.Response(500, text="oops")):
        token_endpoint["reply"] = reply
        with pytest.raises(HTTPException) as e:
            asyncio.run(AuthService.ensure_valid_spotify_token(user, db))
        assert not isinstance(e.value, SpotifyRevokedError)
    assert user.spotify_revoked_at is None


def test_cron_check_notices_removed_access(db, user, token_endpoint):
    assert asyncio.run(user_service.check_spotify_access(db)) == {"checked": 1, "revoked": 0}
    assert token_endpoint["calls"] == 0  # a valid token isn't refreshed
    _expire(db, user)
    token_endpoint["reply"] = httpx.Response(400, json={"error": "invalid_grant"})
    assert asyncio.run(user_service.check_spotify_access(db)) == {"checked": 1, "revoked": 1}
    assert user.spotify_revoked_at is not None
    # Already marked: not checked again
    assert asyncio.run(user_service.check_spotify_access(db)) == {"checked": 0, "revoked": 0}


def test_disconnected_accounts_are_deleted_after_the_grace_period(client, db, user, spotify):
    from helpers import make_rotation, spotify_item

    make_rotation(client, spotify, [spotify_item("a", 10)])
    user.spotify_revoked_at = utcnow() - user_service.DISCONNECT_GRACE + timedelta(hours=1)
    db.commit()
    assert user_service.purge_disconnected(db) == 0
    user.spotify_revoked_at = utcnow() - user_service.DISCONNECT_GRACE - timedelta(minutes=1)
    db.commit()
    assert user_service.purge_disconnected(db) == 1
    assert db.query(UserDB).count() == 0 and db.query(RotationDB).count() == 0
