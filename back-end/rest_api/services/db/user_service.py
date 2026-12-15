import logging
from datetime import timedelta

import httpx
import sqlalchemy.orm as orm
from fastapi import HTTPException

from rest_api.clock import utcnow
from rest_api.database.models.user import DEMO, UserDB
from rest_api.models.user import User
from rest_api.services.auth_service import AuthService, SpotifyRevokedError

logger = logging.getLogger(__name__)

# How long an account stays after Spotify access is found removed, so a user who logs back in
# keeps everything. Spotify's Developer Terms (V.8) require deletion within 5 days of a
# disconnect; the daily cron notices one within a day, so 2 days keeps well inside that.
DISCONNECT_GRACE = timedelta(days=2)


def create_user(db: orm.Session, user: User) -> UserDB:
    new_user = UserDB(**user.model_dump())
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user


def delete_user(db: orm.Session, user_id: int) -> bool:
    existing_user = db.query(UserDB).filter(UserDB.id == user_id).first()
    if not existing_user:
        return False
    db.delete(existing_user)
    db.commit()
    return True


async def check_spotify_access(db: orm.Session) -> dict[str, int]:
    """Cron: make sure every real account's Spotify token still works, refreshing expired
    ones, so a removed access (invalid_grant) is noticed within a day even for someone who
    doesn't open PlayLS. Other failures are logged and tried again tomorrow."""
    stats = {"checked": 0, "revoked": 0}
    ids = [uid for (uid,) in db.query(UserDB.id).filter(
        UserDB.provider != DEMO, UserDB.refresh_token.isnot(None), UserDB.spotify_revoked_at.is_(None)
    ).order_by(UserDB.id)]
    for user_id in ids:
        user = db.get(UserDB, user_id)
        if user is None:
            continue
        stats["checked"] += 1
        try:
            await AuthService.ensure_valid_spotify_token(user, db)
        except SpotifyRevokedError:
            stats["revoked"] += 1
        except (HTTPException, httpx.HTTPError):
            logger.warning("Spotify token check failed", exc_info=True)
    return stats


def purge_disconnected(db: orm.Session) -> int:
    """Cron: delete accounts whose Spotify access has been gone for DISCONNECT_GRACE."""
    cutoff = utcnow() - DISCONNECT_GRACE
    ids = [uid for (uid,) in db.query(UserDB.id).filter(
        UserDB.provider != DEMO, UserDB.spotify_revoked_at.isnot(None), UserDB.spotify_revoked_at <= cutoff
    )]
    for user_id in ids:
        delete_user(db, user_id)
    return len(ids)
