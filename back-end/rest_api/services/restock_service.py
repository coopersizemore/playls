"""Restocking a rotation: the four sources, adding a song, and "Not now" feedback.

Spotify stays the source of truth: adding a song writes it to the playlist right away
and upserts its rotation_track row so it's in rotation immediately (the next sync
reconciles anything else).
"""
import json
import logging
import random
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

import httpx
import sqlalchemy.orm as orm
from fastapi import HTTPException
from sqlalchemy import func

from rest_api.clock import to_naive_utc, utcnow
from rest_api.database.models.curated_pick import CuratedPickDB
from rest_api.database.models.listening import API as PLAY_API
from rest_api.database.models.listening import PlayEventDB, TopTrackDB
from rest_api.database.models.restock_block import RestockBlockDB
from rest_api.database.models.restock_feedback import (
    ADD,
    BRING_BACK,
    PICKS,
    REDISCOVER,
    SKIP,
    SUGGESTED,
    RestockFeedbackDB,
)
from rest_api.database.models.review_event import KEEP, ReviewEventDB
from rest_api.database.models.rotation import RotationDB
from rest_api.database.models.rotation_track import ACTIVE, PENDING_REMOVAL, REMOVED, RotationTrackDB
from rest_api.database.models.suggestion_cache import SuggestionCacheDB
from rest_api.database.models.user import UserDB
from rest_api.models.restock import CandidateOut, CandidatePlaysOut, DeckOut, SearchOut
from rest_api.services import listening_logic
from rest_api.services import listening_service as listening
from rest_api.services import preferences as prefs
from rest_api.services import restock_logic as logic
from rest_api.services.auth_service import SUGGESTION_SCOPES, missing_scopes
from rest_api.services.db.rotation_service import track_out
from rest_api.services.rotation_logic import local_day_start
from rest_api.services.spotify.spotify_service import SpotifyAPIError
from rest_api.services.spotify.spotify_service import SpotifyService as ss
from rest_api.services.sync_service import source_add, source_remove, write_adopting_snapshot

logger = logging.getLogger(__name__)

SUGGESTION_CACHE_HOURS = 6
LIKED_RECENT_PAGES = 4  # newest 200 liked songs...
SEED_ARTISTS = 5  # ...plus searches from the top 5 artists
SEED_ALBUMS = 3  # ...and the 3 albums the user plays most


# ---------- shared lookups ----------

def _today(tz_offset_minutes: int):
    return local_day_start(utcnow(), tz_offset_minutes)


def rotation_rows(db: orm.Session, rotation: RotationDB) -> dict[str, RotationTrackDB]:
    return {r.track_id: r for r in db.query(RotationTrackDB).filter(RotationTrackDB.rotation_id == rotation.id)}


class RotationSongs:
    """A rotation's rows, looked up by track id or, failing that, by song (logic.song_key),
    so a relinked or re-released copy of a song counts as the same song."""

    def __init__(self, rows: dict[str, RotationTrackDB]):
        self.by_id = rows
        self.by_key: dict[str, RotationTrackDB] = {}
        for row in rows.values():
            key = logic.song_key(row.title, row.artists)
            current = self.by_key.get(key) if key else None
            # Prefer a row that's still in the rotation over a removed copy
            if key and (current is None or (current.status == REMOVED and row.status != REMOVED)):
                self.by_key[key] = row

    def find(self, track_id: str, title: str | None = None, artists: str | None = None) -> RotationTrackDB | None:
        row = self.by_id.get(track_id)
        if row is None:
            key = logic.song_key(title, artists)
            row = self.by_key.get(key) if key else None
        return row

    def find_meta(self, meta: dict[str, Any]) -> RotationTrackDB | None:
        return self.find(meta["track_id"], meta.get("title"), meta.get("artists"))


def rotation_songs(db: orm.Session, rotation: RotationDB) -> RotationSongs:
    return RotationSongs(rotation_rows(db, rotation))


def in_other_rotations(db: orm.Session, user: UserDB, rotation: RotationDB) -> set:
    """Track ids and song keys (logic.song_key) live in the user's other rotations."""
    rows = (
        db.query(RotationTrackDB.track_id, RotationTrackDB.title, RotationTrackDB.artists)
        .join(RotationDB, RotationTrackDB.rotation_id == RotationDB.id)
        .filter(
            RotationDB.owner_id == user.id,
            RotationDB.id != rotation.id,
            RotationTrackDB.status.in_((ACTIVE, PENDING_REMOVAL)),
        )
    )
    found = set()
    for track_id, title, artists in rows:
        found.add(track_id)
        key = logic.song_key(title, artists)
        if key:
            found.add(key)
    return found


def is_elsewhere(elsewhere: set, meta: dict[str, Any]) -> bool:
    key = logic.song_key(meta.get("title"), meta.get("artists"))
    return meta["track_id"] in elsewhere or (key is not None and key in elsewhere)


def skip_counts(db: orm.Session, user: UserDB) -> Counter:
    """Fading "Not now" count per track for this user (any source, any rotation).

    Each skip counts 1.0 when fresh and halves every SKIP_HALF_LIFE_DAYS, so the
    penalty wears off over time. Unknown tracks read as 0.
    """
    now = utcnow()
    rows = db.query(RestockFeedbackDB.track_id, RestockFeedbackDB.created_at).filter(
        RestockFeedbackDB.user_id == user.id, RestockFeedbackDB.action == SKIP
    )
    effective: Counter = Counter()
    for track_id, created_at in rows:
        effective[track_id] += logic.skip_decay(created_at, now)
    return effective


def _skipped_since(db: orm.Session, user: UserDB, since) -> set:
    rows = db.query(RestockFeedbackDB.track_id).filter(
        RestockFeedbackDB.user_id == user.id,
        RestockFeedbackDB.action == SKIP,
        RestockFeedbackDB.created_at >= since,
    )
    return {track_id for (track_id,) in rows}


def blocked_ids(db: orm.Session, user: UserDB) -> set:
    """Songs the user asked to stop suggesting (excluded from every deck)."""
    return {t for (t,) in db.query(RestockBlockDB.track_id).filter(RestockBlockDB.user_id == user.id)}


def _seed(user: UserDB, rotation: RotationDB, source: str, day_start) -> int:
    return logic.daily_seed(user.id, rotation.id, source, day_start.date().isoformat())


def _candidate(meta: dict[str, Any], source: str, **extra) -> CandidateOut:
    return CandidateOut(
        track_id=meta["track_id"],
        uri=meta["uri"],
        title=meta["title"],
        artists=meta.get("artists"),
        album=meta.get("album"),
        image_url=meta.get("image_url"),
        duration_ms=meta.get("duration_ms"),
        source=source,
        **extra,
    )


def with_listening(db: orm.Session, user: UserDB, items: list[CandidateOut]) -> list[CandidateOut]:
    """Add recent plays (listening history) to deck cards that have any."""
    found = listening.song_plays(db, user, [c.model_dump() for c in items])
    for c in items:
        p = found.get(c.track_id)
        if p is not None:
            c.listening = CandidatePlaysOut(
                plays=p["plays"], last_played_at=p["last_played_at"], window_days=p["window_days"],
                since_removed=c.listening.since_removed if c.listening else None,
            )
    return items


def row_meta(row) -> dict[str, Any]:
    return {
        "track_id": row.track_id, "uri": row.uri, "title": row.title, "artists": row.artists,
        "album": row.album, "image_url": row.image_url, "duration_ms": row.duration_ms,
    }


# ---------- the user's restock settings ----------

def deck_size(user: UserDB) -> int:
    return prefs.account(user, "deck_size")


def skip_factor(user: UserDB) -> float:
    """Weight left after a fresh Not now (0.5 by default; lower is a stronger Not now)."""
    return prefs.account(user, "not_now_percent") / 100


def recovery_days(user: UserDB) -> int:
    return prefs.account(user, "bring_back_recovery_days")


def discovery_share(user: UserDB) -> float:
    return prefs.account(user, "discovery_percent") / 100


def keep_counts(db: orm.Session, rows: list[RotationTrackDB]) -> Counter:
    """{rotation_track id: plain keeps} for these rows (a past keep boosts a song's bring-back weight)."""
    if not rows:
        return Counter()
    return Counter({
        row_id: n for row_id, n in db.query(ReviewEventDB.rotation_track_id, func.count())
        .filter(ReviewEventDB.rotation_track_id.in_([r.id for r in rows]), ReviewEventDB.action == KEEP)
        .group_by(ReviewEventDB.rotation_track_id)
    })


# ---------- 1. bring back ----------

def bring_back_deck(db: orm.Session, rotation: RotationDB, user: UserDB, tz_offset_minutes: int = 0) -> DeckOut:
    now = utcnow()
    today = _today(tz_offset_minutes)
    hidden = _skipped_since(db, user, today) | blocked_ids(db, user)
    skips = skip_counts(db, user)
    removed = [
        r for r in db.query(RotationTrackDB).filter(
            RotationTrackDB.rotation_id == rotation.id, RotationTrackDB.status == REMOVED
        )
        if r.track_id not in hidden and r.is_playable
    ]
    keeps = keep_counts(db, removed)
    played = listening.plays_since(db, user, removed)  # {row id: (plays since removal, top track)}
    weights = [
        logic.bring_back_weight(
            r.removed_at, now, skips[r.track_id], keeps[r.id], recovery_days(user), skip_factor(user),
            *played.get(r.id, (0, False)),
        )
        for r in removed
    ]
    ordered = logic.weighted_order(
        list(zip(removed, weights, strict=True)), weights, _seed(user, rotation, BRING_BACK, today)
    )
    return DeckOut(source=BRING_BACK, items=with_listening(db, user, [
        _candidate(row_meta(r), BRING_BACK, score=round(w, 4),
                   reason=logic.bring_back_reason(r.removed_at, now, keeps[r.id], played.get(r.id, (0,))[0]))
        for r, w in ordered[:deck_size(user)]
    ]))


# ---------- 2. PlayLS picks ----------

def active_picks_query(db: orm.Session, now):
    return db.query(CuratedPickDB).filter(
        (CuratedPickDB.starts_at.is_(None)) | (CuratedPickDB.starts_at <= now),
        (CuratedPickDB.ends_at.is_(None)) | (CuratedPickDB.ends_at > now),
    )


def picks_deck(db: orm.Session, rotation: RotationDB, user: UserDB, tz_offset_minutes: int = 0) -> DeckOut:
    now = utcnow()
    songs = rotation_songs(db, rotation)
    skipped_today = _skipped_since(db, user, _today(tz_offset_minutes)) | blocked_ids(db, user)
    skips = skip_counts(db, user)
    seen, picks, already_in = set(), [], set()
    for pick in active_picks_query(db, now).order_by(CuratedPickDB.created_at.desc(), CuratedPickDB.id.desc()):
        row = songs.find(pick.track_id, pick.title, pick.artists)
        if row and row.status != REMOVED:
            already_in.add(pick.track_id)  # reported, so an empty deck can explain itself
            continue
        if pick.track_id in seen or pick.track_id in skipped_today:
            continue
        seen.add(pick.track_id)
        picks.append(pick)
    # Newest first, but songs the user has passed on before sink to the back
    picks.sort(key=lambda p: skips[p.track_id])
    return DeckOut(source=PICKS, items=with_listening(db, user, [
        _candidate(row_meta(p), PICKS, note=p.note, reason=p.note or "PlayLS pick")
        for p in picks[:deck_size(user)]
    ]), already_in_rotation=len(already_in))


# ---------- 3. suggested for you ----------

async def _safe(label: str, coro):
    """Run one signal source; a failure (or missing scope) skips it instead of failing the deck."""
    try:
        return await coro
    except (SpotifyAPIError, httpx.HTTPError):
        logger.warning("Suggestion source %s failed", label, exc_info=True)
        return None


async def _gather_signals(db: orm.Session, user: UserDB) -> dict[str, Any]:
    """Collect listening signals from Spotify into {track_id: {meta, features}} (about 15–20 calls)."""
    missing = missing_scopes(user, SUGGESTION_SCOPES)
    candidates: dict[str, dict[str, Any]] = {}

    def add(item, **features):
        meta = logic.track_meta(item)
        if meta is None:
            return None
        entry = candidates.setdefault(meta["track_id"], {"meta": meta, "features": {}})
        f = entry["features"]
        for key, value in features.items():
            if key == "top":
                f.setdefault("top", {}).update(value)
            elif key == "recent_plays":
                f["recent_plays"] = f.get("recent_plays", 0) + value
            elif key in ("discovery", "seed"):
                f.setdefault(key, value)  # first seed wins
            else:
                f[key] = value
        return meta

    top_tracks: dict[str, list[dict]] = {}
    artist_rank: dict[str, int] = {}
    artist_names: list[str] = []

    if "user-top-read" not in missing:
        for window in ("short_term", "medium_term", "long_term"):
            page = await _safe(f"top:{window}", ss.get_top_items("tracks", user, db, time_range=window))
            items = (page or {}).get("items") or []
            top_tracks[window] = items
            for rank, item in enumerate(items):
                add(item, top={window: rank})
        page = await _safe("top:artists", ss.get_top_items("artists", user, db, time_range="medium_term", limit=20))
        artists = (page or {}).get("items") or []
        for rank, artist in enumerate(artists):
            if artist.get("id"):
                artist_rank.setdefault(artist["id"], rank)
            if artist.get("name"):
                artist_names.append(artist["name"])

    if "user-read-recently-played" not in missing:
        page = await _safe("recent", ss.get_recently_played(user, db))
        for entry in (page or {}).get("items") or []:
            add(entry.get("track"), recent_plays=1)

    if "user-library-read" not in missing:
        total = None
        for i in range(LIKED_RECENT_PAGES):
            page = await _safe(f"liked:{i}", ss.get_saved_tracks(user, db, offset=i * 50))
            if not page:
                break
            total = page.get("total")
            for entry in page.get("items") or []:
                add(entry.get("track"), liked_at=entry.get("added_at"))
            if not page.get("next"):
                break
        # One random page from deeper in the library, so old favorites resurface too
        if total and total > LIKED_RECENT_PAGES * 50:
            offset = random.randrange(LIKED_RECENT_PAGES * 50, total, 50)
            page = await _safe("liked:deep", ss.get_saved_tracks(user, db, offset=offset))
            for entry in (page or {}).get("items") or []:
                add(entry.get("track"), liked_at=entry.get("added_at"))

    # Discoveries: search from the user's favorite artists and most-played albums
    def clean(s: str) -> str:
        return s.replace('"', "").strip()

    for name in logic.dedupe(artist_names)[:SEED_ARTISTS]:
        result = await _safe(f"search:artist:{name}", ss.search(f'artist:"{clean(name)}"', user, db, "track", 10))
        for item in ((result or {}).get("tracks") or {}).get("items") or []:
            add(item, discovery="artist", seed=name)

    album_counts: Counter = Counter()
    album_info: dict[str, tuple] = {}
    for window in ("short_term", "medium_term"):
        for item in top_tracks.get(window, []):
            album = item.get("album") or {}
            if album.get("id") and album.get("album_type", "album") != "single":
                album_counts[album["id"]] += 1
                artist = ((album.get("artists") or item.get("artists") or [{}])[0]).get("name", "")
                album_info[album["id"]] = (album.get("name") or "", artist)
    for album_id, _ in album_counts.most_common(SEED_ALBUMS):
        album_name, artist = album_info[album_id]
        q = f'album:"{clean(album_name)}"' + (f' artist:"{clean(artist)}"' if artist else "")
        result = await _safe(f"search:album:{album_name}", ss.search(q, user, db, "track", 10))
        for item in ((result or {}).get("tracks") or {}).get("items") or []:
            add(item, discovery="album", seed=album_name)

    for entry in candidates.values():
        ranks = [artist_rank[a] for a in entry["meta"].get("artist_ids", []) if a in artist_rank]
        if ranks:
            entry["features"]["artist_rank"] = min(ranks)
            entry["features"]["artist_rank_total"] = max(len(artist_rank), 1)

    return {"candidates": candidates, "missing_scopes": missing}


async def suggestion_signals(db: orm.Session, user: UserDB, refresh: bool = False) -> dict[str, Any]:
    """Cached listening signals (refreshed every few hours, or on demand)."""
    cache = db.get(SuggestionCacheDB, user.id)
    fresh = cache and cache.created_at > utcnow() - timedelta(hours=SUGGESTION_CACHE_HOURS)
    # Re-gather if the cache predates a reconnect that granted new scopes
    if fresh and not refresh and cache.payload.get("missing_scopes") == missing_scopes(user, SUGGESTION_SCOPES):
        return cache.payload
    payload = await _gather_signals(db, user)
    if cache is None:
        db.add(SuggestionCacheDB(user_id=user.id, payload=payload, created_at=utcnow()))
    else:
        cache.payload = payload
        cache.created_at = utcnow()
    db.commit()
    return payload


async def suggested_deck(
    db: orm.Session, rotation: RotationDB, user: UserDB, tz_offset_minutes: int = 0, refresh: bool = False
) -> DeckOut:
    payload = await suggestion_signals(db, user, refresh)
    now = utcnow()
    today = _today(tz_offset_minutes)
    # In the rotation, or removed from it (that's "bring back"), under any of the song's track ids
    songs = rotation_songs(db, rotation)
    skipped_today = _skipped_since(db, user, today) | blocked_ids(db, user)
    skips = skip_counts(db, user)
    elsewhere = in_other_rotations(db, user, rotation)

    known, discoveries = [], []
    for track_id, entry in payload["candidates"].items():
        if songs.find_meta(entry["meta"]) is not None or track_id in skipped_today:
            continue
        score, reason = logic.score_suggestion(
            entry["features"], skips[track_id], is_elsewhere(elsewhere, entry["meta"]), now, skip_factor(user)
        )
        if score <= 0:
            continue
        item = (_candidate(entry["meta"], SUGGESTED, reason=reason, score=round(score, 4)), score)
        (discoveries if logic.is_discovery(entry["features"]) else known).append(item)

    seed = _seed(user, rotation, SUGGESTED, today)

    def order(items, salt):
        return [c for c, _ in logic.weighted_order(items, [s for _, s in items], seed + salt)]

    deck = logic.blend(order(known, 0), order(discoveries, 1), deck_size(user), discovery_share(user))
    return DeckOut(
        source=SUGGESTED, items=with_listening(db, user, deck), missing_scopes=payload.get("missing_scopes", [])
    )


# ---------- 4. rediscover (listening history) ----------

REDISCOVER_PAST_DAYS = (90, 365)  # "back then": 3 to 12 months ago
REDISCOVER_RECENT_DAYS = 60  # "lately"
REDISCOVER_MIN_PAST_PLAYS = 5
REDISCOVER_MAX_RECENT_PLAYS = 1
REDISCOVER_MAX_LOOKUPS = 10  # Spotify searches per deck for songs known only from the account-data export


async def rediscover_deck(
    db: orm.Session, rotation: RotationDB, user: UserDB, tz_offset_minutes: int = 0
) -> DeckOut:
    """Songs the user played a lot 3 to 12 months ago (or a long-term top track) but hardly in
    the last 60 days, and that aren't in any of their rotations. Needs 60+ days of history
    to say "not lately".

    Songs known only from the account-data export have no Spotify id yet: those near the top of
    the deck are looked up (a few per load; see listening.resolve_imported_song), and the ones
    search couldn't find are left out. Songs from an Extended history import have an id but no
    artwork: the deck's are filled in with one batch lookup (listening.fill_imported_details)."""
    now = utcnow()
    recent_start = now - timedelta(days=REDISCOVER_RECENT_DAYS)
    if not listening.enabled(user) or user.listening_since is None or user.listening_since > recent_start:
        return DeckOut(source=REDISCOVER, items=[])
    past_lo = now - timedelta(days=REDISCOVER_PAST_DAYS[1])
    past_hi = now - timedelta(days=REDISCOVER_PAST_DAYS[0])
    long_term = {
        k for (k,) in db.query(TopTrackDB.song_key).filter(
            TopTrackDB.user_id == user.id, TopTrackDB.time_range == "long_term"
        ) if k
    }
    songs: dict[str, dict[str, Any]] = {}
    rows = db.query(PlayEventDB).filter(PlayEventDB.user_id == user.id, PlayEventDB.played_at >= past_lo).order_by(
        PlayEventDB.played_at
    )
    for p in rows:
        if p.ms_played is not None and p.ms_played < listening_logic.PLAY_MIN_MS:
            continue
        key = p.song_key or p.track_id
        song = songs.setdefault(key, {"past": 0, "recent": 0, "last": None, "months": Counter(), "meta": None})
        if past_lo <= p.played_at < past_hi:
            song["past"] += 1
            song["months"][p.played_at.month] += 1
        if p.played_at >= recent_start:
            song["recent"] += 1
        song["last"] = p.played_at
        # Prefer plays with a real track id, then captured plays for display (imported ones
        # have no artwork)
        real = not listening.is_placeholder(p.track_id)
        current = song["meta"]
        if current is None or (real and listening.is_placeholder(current["track_id"])) or (
            real and p.source == PLAY_API and current["image_url"] is None
        ):
            song["meta"] = {
                "track_id": p.track_id, "uri": p.uri or f"spotify:track:{p.track_id}",
                "title": p.title or "Unknown track", "artists": p.artists, "album": p.album,
                "image_url": p.image_url, "duration_ms": p.duration_ms,
            }
    today = _today(tz_offset_minutes)
    hidden = _skipped_since(db, user, today) | blocked_ids(db, user)
    skips = skip_counts(db, user)
    in_rotation = rotation_songs(db, rotation)
    elsewhere = in_other_rotations(db, user, rotation)
    picked, weights = [], []
    for key, song in songs.items():
        meta = song["meta"]
        eligible_past = song["past"] >= REDISCOVER_MIN_PAST_PLAYS or (key in long_term and song["past"] >= 1)
        if (
            not eligible_past or song["recent"] > REDISCOVER_MAX_RECENT_PLAYS or meta["track_id"] in hidden
            or meta["track_id"].startswith(listening.UNRESOLVED_PREFIX)
            or in_rotation.find_meta(meta) is not None or is_elsewhere(elsewhere, meta)
        ):
            continue
        idle_days = (now - song["last"]).days if song["last"] else 0
        weight = song["past"] * (1 + min(idle_days, 180) / 180) * logic.skip_multiplier(
            skips[meta["track_id"]], skip_factor(user)
        )
        peak = song["months"].most_common(1)[0][0] if song["months"] else None
        picked.append((meta, listening_logic.rediscover_reason(song["past"], peak), weight))
        weights.append(weight)
    ordered = logic.weighted_order(picked, weights, _seed(user, rotation, REDISCOVER, today))
    items, lookups = [], 0
    for meta, reason, w in ordered:
        if len(items) >= deck_size(user):
            break
        if listening.is_placeholder(meta["track_id"]):
            if lookups >= REDISCOVER_MAX_LOOKUPS:
                continue
            lookups += 1
            found = await listening.resolve_imported_song(db, user, meta["track_id"])
            if found is None or found["track_id"] in hidden or is_elsewhere(elsewhere, found):
                continue
            meta = found
        items.append(_candidate(meta, REDISCOVER, reason=reason, score=round(w, 4)))
    # Songs known only from an Extended history import have no artwork: look them up in one
    # batch, and leave out the ones Spotify no longer has a playable version of
    bare = [c.track_id for c in items if not c.image_url]
    if bare:
        details = await listening.fill_imported_details(db, user, bare)
        kept = []
        for c in items:
            if c.track_id in details:
                if details[c.track_id] is None:
                    continue
                d = details[c.track_id]
                c.image_url, c.album, c.duration_ms = d["image_url"], d["album"] or c.album, d["duration_ms"]
            kept.append(c)
        items = kept
    return DeckOut(source=REDISCOVER, items=with_listening(db, user, items))


# ---------- 5. search ----------

async def search(db: orm.Session, rotation: RotationDB, user: UserDB, q: str, offset: int = 0) -> SearchOut:
    result = await ss.search(q, user, db, "track", 10, offset)
    page = (result or {}).get("tracks") or {}
    songs = rotation_songs(db, rotation)
    items = []
    for item in page.get("items") or []:
        meta = logic.track_meta(item)
        if meta is None:
            continue
        row = songs.find_meta(meta)
        items.append(_candidate(meta, "search", in_rotation=bool(row and row.status != REMOVED)))
    next_offset = offset + 10 if page.get("next") and offset + 10 <= 1000 else None
    return SearchOut(items=with_listening(db, user, items), next_offset=next_offset)


# ---------- actions ----------

async def _spotify_track_meta(db: orm.Session, user: UserDB, track_id: str) -> dict[str, Any] | None:
    """A track's metadata from Spotify (None if it isn't a track); an unknown id is a 404."""
    try:
        return logic.track_meta(await ss.get_track(track_id, user, db))
    except SpotifyAPIError as e:
        if e.upstream_status in (400, 404):
            raise HTTPException(status_code=404, detail="Track not found") from e
        raise


async def _resolve_meta(db: orm.Session, user: UserDB, track_id: str, row: RotationTrackDB | None):
    if row is not None:
        return row_meta(row)
    pick = db.query(CuratedPickDB).filter(CuratedPickDB.track_id == track_id).first()
    if pick is not None:
        return row_meta(pick)
    cache = db.get(SuggestionCacheDB, user.id)
    cached = ((cache.payload if cache else {}) or {}).get("candidates", {}).get(track_id)
    if cached:
        return cached["meta"]
    # A song from the listening history (Rediscover), if a captured play has its details
    play = db.query(PlayEventDB).filter(
        PlayEventDB.user_id == user.id, PlayEventDB.track_id == track_id, PlayEventDB.image_url.isnot(None)
    ).order_by(PlayEventDB.played_at.desc()).first()
    if play is not None and play.uri and play.title:
        return {
            "track_id": track_id, "uri": play.uri, "title": play.title, "artists": play.artists,
            "album": play.album, "image_url": play.image_url, "duration_ms": play.duration_ms,
        }
    meta = await _spotify_track_meta(db, user, track_id)
    if meta is None:
        raise HTTPException(status_code=400, detail="Only Spotify tracks can be added")
    return meta


async def add_to_rotation(db: orm.Session, rotation: RotationDB, user: UserDB, track_id: str, source: str):
    """Add a song to the rotation's Spotify playlist now, and to the rotation itself.
    Call under sync_service.sync_claim (the route does)."""
    row = db.query(RotationTrackDB).filter(
        RotationTrackDB.rotation_id == rotation.id, RotationTrackDB.track_id == track_id
    ).first()
    if row is not None and row.status in (ACTIVE, PENDING_REMOVAL):
        raise HTTPException(status_code=409, detail="That song is already in this rotation")
    meta = await _resolve_meta(db, user, track_id, row)
    if row is None:
        # The same song under another track id (relinked, or a single vs. the album cut)
        same = rotation_songs(db, rotation).find_meta(meta)
        if same is not None and same.status in (ACTIVE, PENDING_REMOVAL):
            raise HTTPException(status_code=409, detail="That song is already in this rotation")

    # A playlist add, or a like for a Liked Songs rotation
    await write_adopting_snapshot(db, rotation, user, lambda: source_add(db, rotation, user, [meta["uri"]]))

    now = utcnow()
    if row is None:
        row = RotationTrackDB(rotation_id=rotation.id, track_id=track_id)
        db.add(row)
    row.uri, row.title, row.artists = meta["uri"], meta["title"], meta.get("artists")
    row.album, row.image_url, row.duration_ms = meta.get("album"), meta.get("image_url"), meta.get("duration_ms")
    previous = _row_state(row)
    # A fresh start: comes due one interval from now
    row.status, row.added_at, row.last_kept_at, row.keep_multiplier = ACTIVE, now, None, 1
    row.removed_at = row.removed_by = None
    row.listening_holds = 0
    db.add(RestockFeedbackDB(
        user_id=user.id, rotation_id=rotation.id, track_id=track_id, source=source, action=ADD, created_at=now,
        previous_state=json.dumps(previous),
    ))
    db.commit()
    db.refresh(row)
    return track_out(row, rotation)


# Row fields a restock add overwrites (restored by undo)
_UNDO_FIELDS = ("status", "added_at", "last_kept_at", "keep_multiplier", "removed_at", "removed_by")


def _row_state(row: RotationTrackDB | None) -> dict[str, Any]:
    if row is None or row.id is None:
        return {"created": True}
    return {
        f: (v.isoformat() if hasattr(v, "isoformat") else v)
        for f in _UNDO_FIELDS for v in [getattr(row, f)]
    }


def _restore_row(row: RotationTrackDB, state: dict[str, Any]) -> None:
    for f in _UNDO_FIELDS:
        value = state.get(f)
        if f in ("added_at", "last_kept_at", "removed_at") and value is not None:
            value = datetime.fromisoformat(value)
        setattr(row, f, value)


async def undo_last(db: orm.Session, rotation: RotationDB, user: UserDB, track_id: str) -> str:
    """Undo the latest restock decision on a song in this rotation. Returns what was undone.

    - Not now: forgotten (the song can show up again today, at full weight).
    - Add: taken back out of the Spotify playlist, and the song's row goes back to how it was
      (a brought-back song is removed again with its old removal date and history). Only
      while nothing has happened to it since: no review, still active. Call under sync_claim.
    "Stop suggesting" is undone separately (DELETE /user/me/blocked-songs/{id}).
    """
    feedback = db.query(RestockFeedbackDB).filter(
        RestockFeedbackDB.user_id == user.id,
        RestockFeedbackDB.rotation_id == rotation.id,
        RestockFeedbackDB.track_id == track_id,
    ).order_by(RestockFeedbackDB.created_at.desc(), RestockFeedbackDB.id.desc()).first()
    if feedback is None:
        raise HTTPException(status_code=404, detail="Nothing to undo for this song")
    if feedback.action == SKIP:
        db.delete(feedback)
        db.commit()
        return SKIP

    row = db.query(RotationTrackDB).filter(
        RotationTrackDB.rotation_id == rotation.id, RotationTrackDB.track_id == track_id
    ).first()
    reviewed_since = row is not None and db.query(ReviewEventDB).filter(
        ReviewEventDB.rotation_track_id == row.id, ReviewEventDB.created_at >= feedback.created_at
    ).first() is not None
    if feedback.previous_state is None or row is None or row.status != ACTIVE or reviewed_since:
        raise HTTPException(
            status_code=409, detail="That song has changed since it was added. Remove it from Review instead."
        )
    state = json.loads(feedback.previous_state)
    await write_adopting_snapshot(db, rotation, user, lambda: source_remove(db, rotation, user, [row.uri]))
    if state.get("created"):
        db.delete(row)
    else:
        _restore_row(row, state)
    db.delete(feedback)
    db.commit()
    return ADD


def record_skip(db: orm.Session, rotation: RotationDB, user: UserDB, track_id: str, source: str) -> None:
    """"Not now": hides the song for the rest of today and halves its future weight."""
    db.add(RestockFeedbackDB(
        user_id=user.id, rotation_id=rotation.id, track_id=track_id, source=source, action=SKIP,
        created_at=utcnow(),
    ))
    db.commit()


async def block_suggestions(db: orm.Session, rotation: RotationDB, user: UserDB, track_id: str):
    """"Stop suggesting": never offer this song in a restock deck again (until resumed)."""
    existing = db.query(RestockBlockDB).filter(
        RestockBlockDB.user_id == user.id, RestockBlockDB.track_id == track_id
    ).first()
    if existing is not None:
        return existing
    row = db.query(RotationTrackDB).filter(
        RotationTrackDB.rotation_id == rotation.id, RotationTrackDB.track_id == track_id
    ).first()
    meta = await _resolve_meta(db, user, track_id, row)
    block = RestockBlockDB(
        user_id=user.id, track_id=track_id, title=meta["title"], artists=meta.get("artists"),
        image_url=meta.get("image_url"), created_at=utcnow(),
    )
    db.add(block)
    db.commit()
    db.refresh(block)
    return block


def list_blocks(db: orm.Session, user: UserDB) -> list:
    return db.query(RestockBlockDB).filter(RestockBlockDB.user_id == user.id).order_by(
        RestockBlockDB.created_at.desc(), RestockBlockDB.id.desc()
    ).all()


def unblock(db: orm.Session, user: UserDB, track_id: str) -> bool:
    deleted = db.query(RestockBlockDB).filter(
        RestockBlockDB.user_id == user.id, RestockBlockDB.track_id == track_id
    ).delete()
    db.commit()
    return bool(deleted)


# ---------- curation (admin) ----------

async def create_pick(db: orm.Session, admin: UserDB, track_id: str, note, starts_at, ends_at) -> CuratedPickDB:
    meta = await _spotify_track_meta(db, admin, track_id)
    if meta is None:
        raise HTTPException(status_code=400, detail="Only Spotify tracks can be picks")
    starts_at = to_naive_utc(starts_at) if starts_at else None
    ends_at = to_naive_utc(ends_at) if ends_at else None
    if starts_at and ends_at and ends_at <= starts_at:
        raise HTTPException(status_code=422, detail="ends_at must be after starts_at")
    pick = CuratedPickDB(
        track_id=meta["track_id"], uri=meta["uri"], title=meta["title"], artists=meta.get("artists"),
        album=meta.get("album"), image_url=meta.get("image_url"), duration_ms=meta.get("duration_ms"),
        note=note, starts_at=starts_at, ends_at=ends_at, created_by=admin.id, created_at=utcnow(),
    )
    db.add(pick)
    db.commit()
    db.refresh(pick)
    return pick


def update_pick(db: orm.Session, pick: CuratedPickDB, changes: dict[str, Any]) -> CuratedPickDB:
    """Apply an admin's edits (note and/or active window). `changes` holds only fields sent."""
    if "note" in changes:
        pick.note = (changes["note"] or "").strip() or None
    for key in ("starts_at", "ends_at"):
        if key in changes:
            setattr(pick, key, to_naive_utc(changes[key]) if changes[key] else None)
    if pick.starts_at and pick.ends_at and pick.ends_at <= pick.starts_at:
        db.rollback()
        raise HTTPException(status_code=422, detail="The end date must be after the start date")
    db.commit()
    db.refresh(pick)
    return pick
