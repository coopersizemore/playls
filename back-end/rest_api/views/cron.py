"""Scheduled jobs, called by Vercel Cron (see vercel.json "crons").

Vercel sends `Authorization: Bearer $CRON_SECRET` when the CRON_SECRET env var is set.
Without CRON_SECRET the route is disabled (404), so it can never run unauthenticated.
"""
import hmac
import logging
import os

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from ..database.config import get_db
from ..services import listening_service, telemetry
from ..services.auto_restock_service import run_all
from ..services.db import user_service
from ..services.demo import demo_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cron", tags=["cron"], include_in_schema=False)


def _check_secret(authorization: str | None) -> None:
    secret = os.getenv("CRON_SECRET", "")
    if not secret:
        raise HTTPException(status_code=404, detail="Not Found")
    expected = f"Bearer {secret}"
    if not authorization or not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.get("/auto-restock")
async def auto_restock(authorization: str | None = Header(None), db: Session = Depends(get_db)):
    """Daily: save everyone's latest plays, then rotate out and restock every auto rotation
    that's due. Also checks every account's Spotify access and deletes accounts disconnected
    from Spotify, and runs the retention purges."""
    _check_secret(authorization)
    # Listening first, so auto rotations rotate out with fresh plays
    listening_stats = await listening_service.capture_all(db)
    stats = await run_all(db)
    stats["listening"] = listening_stats
    stats["spotify_access"] = await user_service.check_spotify_access(db)
    stats["disconnected_purged"] = user_service.purge_disconnected(db)  # Spotify Terms: within 5 days
    stats["listening_purged"] = listening_service.purge(db)  # 1-year retention
    stats["analytics_purged"] = telemetry.purge(db)  # 6-month retention
    stats["demo_purged"] = demo_service.purge_expired(db)  # demo accounts last a day
    logger.info("Cron auto-restock: %s", stats)
    return stats
