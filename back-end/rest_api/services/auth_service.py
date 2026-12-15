import os
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from fastapi import Depends, HTTPException, Request, Response, status
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from .. import request_context
from ..clock import utcnow
from ..database.config import get_db
from ..database.models.user import DEMO, UserDB

# JWT Configuration
# No fallback: a known default key would let anyone forge tokens for any user.
# The placeholders below have been published in this repo, so they're rejected too.
_PUBLISHED_PLACEHOLDER_KEYS = {
    "your-super-secret-jwt-key-change-this-in-production",
    "your-secret-key-here-change-in-production",
}
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY or SECRET_KEY in _PUBLISHED_PLACEHOLDER_KEYS or len(SECRET_KEY) < 32:
    raise RuntimeError("SECRET_KEY must be set to a random value of 32+ characters (see back-end/env.example)")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # one week; re-login via Spotify after that

# The app session is a JWT in an httpOnly cookie, so page JavaScript can never read it
SESSION_COOKIE = "playls_session"
SESSION_COOKIE_PATH = "/api"

# Browsers won't attach this header cross-site without a CORS preflight (which we never
# allow), so requiring it on state-changing requests blocks CSRF on top of SameSite=Lax
CSRF_HEADER = "X-Requested-With"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def is_https(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def set_session_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path=SESSION_COOKIE_PATH,
        httponly=True,
        secure=is_https(request),
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path=SESSION_COOKIE_PATH)


# Demo mode (services/demo): its own cookie, read only on requests that carry DEMO_HEADER
# (the frontend sends it on every request from /demo). A cookie from one mode never
# authenticates the other, so a real session and a demo can be open side by side.
DEMO_SESSION_COOKIE = "playls_demo_session"
DEMO_HEADER = "X-PlayLS-Demo"
DEMO_SESSION_HOURS = 24


def is_demo_request(request: Request) -> bool:
    return request.headers.get(DEMO_HEADER) == "1"


def set_demo_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        DEMO_SESSION_COOKIE,
        token,
        max_age=DEMO_SESSION_HOURS * 3600,
        path=SESSION_COOKIE_PATH,
        httponly=True,
        secure=is_https(request),
        samesite="lax",
    )


def clear_demo_cookie(response: Response) -> None:
    response.delete_cookie(DEMO_SESSION_COOKIE, path=SESSION_COOKIE_PATH)

# Spotify OAuth Configuration
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")
SPOTIFY_REDIRECT_URI = os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:3000/api/auth/callback")

# Rotation loop (playlist read/write). /me returns id and display_name without scopes.
ROTATION_SCOPES = [
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-private",
    "playlist-modify-public",
]
# Listening signals for restock suggestions (users who logged in before these were
# added must reconnect; see missing_scopes on /api/auth/me)
SUGGESTION_SCOPES = [
    "user-top-read",
    "user-read-recently-played",
    "user-library-read",
]
# Liked Songs rotations: unliking (review removals) and liking (restock adds). Requested on
# every login, but not part of the default missing_scopes() check, so existing users aren't
# asked to reconnect unless they create a Liked Songs rotation.
LIBRARY_WRITE_SCOPES = ["user-library-modify"]
REQUESTED_SCOPES = ROTATION_SCOPES + SUGGESTION_SCOPES + LIBRARY_WRITE_SCOPES
# What /api/auth/me reports as missing (its reconnect prompt)
CORE_SCOPES = ROTATION_SCOPES + SUGGESTION_SCOPES


def missing_scopes(user, wanted=None) -> list[str]:
    """Scopes from `wanted` (default: CORE_SCOPES) the user hasn't granted.

    Users who logged in before scopes were recorded (granted_scopes NULL) are assumed to
    have only the rotation scopes. Demo accounts have every scope (their Spotify is fake).
    """
    if getattr(user, "provider", None) == DEMO:
        return []
    wanted = CORE_SCOPES if wanted is None else wanted
    granted = set((user.granted_scopes or " ".join(ROTATION_SCOPES)).split())
    return [s for s in wanted if s not in granted]


ADMIN_SPOTIFY_IDS = {s.strip() for s in os.getenv("ADMIN_SPOTIFY_IDS", "").split(",") if s.strip()}


def is_admin(user) -> bool:
    return user.provider != DEMO and user.spotify_id in ADMIN_SPOTIFY_IDS


class SpotifyOAuthService:
    """Service for handling Spotify OAuth authentication"""

    @staticmethod
    def get_auth_url() -> tuple[str, str]:
        """Generate Spotify OAuth authorization URL with state parameter"""
        state = secrets.token_urlsafe(32)

        scopes = REQUESTED_SCOPES
        query = urlencode({
            "response_type": "code",
            "client_id": SPOTIFY_CLIENT_ID,
            "redirect_uri": SPOTIFY_REDIRECT_URI,
            "scope": " ".join(scopes),
            "state": state,
        })
        auth_url = f"https://accounts.spotify.com/authorize?{query}"

        return auth_url, state

    @staticmethod
    async def exchange_code_for_tokens(code: str) -> dict:
        """Exchange authorization code for access and refresh tokens"""
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://accounts.spotify.com/api/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": SPOTIFY_REDIRECT_URI,
                    "client_id": SPOTIFY_CLIENT_ID,
                    "client_secret": SPOTIFY_CLIENT_SECRET,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"}
            )

            if response.status_code != 200:
                raise HTTPException(
                    status_code=400,
                    detail="Failed to exchange code for tokens"
                )

            return response.json()

    @staticmethod
    async def get_spotify_user_info(access_token: str) -> dict:
        """Get user information from Spotify API"""
        async with httpx.AsyncClient() as client:
            response = await client.get(
                "https://api.spotify.com/v1/me",
                headers={"Authorization": f"Bearer {access_token}"}
            )

            if response.status_code != 200:
                raise HTTPException(
                    status_code=400,
                    detail="Failed to get user info from Spotify"
                )

            return response.json()

    @staticmethod
    async def refresh_access_token(refresh_token: str) -> dict:
        """Refresh Spotify access token using refresh token"""
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://accounts.spotify.com/api/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": SPOTIFY_CLIENT_ID,
                    "client_secret": SPOTIFY_CLIENT_SECRET,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"}
            )

            if response.status_code != 200:
                if response.status_code == 400 and _oauth_error(response) == "invalid_grant":
                    raise SpotifyRevokedError()
                raise HTTPException(
                    status_code=400,
                    detail="Failed to refresh access token"
                )

            return response.json()


def _oauth_error(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("error") if isinstance(body, dict) else None


class SpotifyRevokedError(HTTPException):
    """Spotify rejected the refresh token (invalid_grant): the user removed PlayLS's access in
    Spotify, or the token is otherwise dead. Only a new login fixes it."""

    def __init__(self):
        super().__init__(status_code=400, detail="PlayLS no longer has access to Spotify. Log in again.")


class AuthService:
    """Service for JWT token management and user authentication"""

    @staticmethod
    def create_access_token(data: dict, expires_delta: timedelta | None = None) -> str:
        """Create JWT access token"""
        to_encode = data.copy()
        if expires_delta:
            expire = utcnow() + expires_delta
        else:
            expire = utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

        to_encode.update({"exp": expire})
        encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
        return encoded_jwt

    @staticmethod
    def verify_token(token: str) -> dict:
        """Verify and decode JWT token"""
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
            user_id = payload.get("sub")
            if user_id is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Could not validate credentials",
                )
            return payload
        except JWTError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
            ) from e

    @staticmethod
    def get_current_user_from_token(
        request: Request,
        db: Session = Depends(get_db)
    ) -> UserDB:
        """Get current authenticated user from the session cookie (the demo cookie on demo requests)"""
        demo = is_demo_request(request)
        token = request.cookies.get(DEMO_SESSION_COOKIE if demo else SESSION_COOKIE)
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated",
            )
        if request.method not in SAFE_METHODS and not request.headers.get(CSRF_HEADER):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing CSRF header",
            )
        payload = AuthService.verify_token(token)
        # JWT "sub" is a string; users.id is an integer (Postgres won't compare them implicitly)
        try:
            user_id = int(payload["sub"])
        except (KeyError, TypeError, ValueError) as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
            ) from e

        user = db.query(UserDB).filter(UserDB.id == user_id).first()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User not found",
            )
        # Each mode's cookie only signs in that mode's accounts
        if demo != (user.provider == DEMO) or demo != bool(payload.get("demo")):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
            )
        if demo:
            # "Skip ahead": the rest of this request runs on the account's clock. This mutates
            # the shared request context (a ContextVar set here, in a threadpool, wouldn't
            # reach the endpoint).
            ctx = request_context.current()
            if ctx is not None:
                ctx.clock_offset_hours = user.demo_clock_offset_hours or 0

        return user

    @staticmethod
    async def ensure_valid_spotify_token(user: UserDB, db: Session, force_refresh: bool = False) -> str:
        """Return a valid Spotify access token, refreshing it if expired (or if force_refresh)"""
        if getattr(user, "provider", None) == DEMO:
            raise RuntimeError("Demo accounts have no Spotify token")
        if not user.access_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="No Spotify access token available"
            )

        # Check if token is expired (with 5 minute buffer)
        expired = user.token_expires_at is not None and user.token_expires_at <= utcnow() + timedelta(minutes=5)
        if force_refresh or expired:
            if not user.refresh_token:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Access token expired and no refresh token available"
                )

            # Refresh the token
            try:
                token_data = await SpotifyOAuthService.refresh_access_token(user.refresh_token)
            except SpotifyRevokedError:
                if user.spotify_revoked_at is None:
                    user.spotify_revoked_at = utcnow()
                    db.commit()
                raise

            # Update user with new token
            user.access_token = token_data["access_token"]
            user.token_expires_at = utcnow() + timedelta(seconds=token_data["expires_in"])

            # Update refresh token if provided
            if "refresh_token" in token_data:
                user.refresh_token = token_data["refresh_token"]
            if token_data.get("scope"):
                user.granted_scopes = token_data["scope"]
            user.spotify_revoked_at = None

            db.commit()
            db.refresh(user)

        return user.access_token

def require_admin(user: UserDB = Depends(AuthService.get_current_user_from_token)) -> UserDB:
    """Dependency for admin-only routes (curating PlayLS picks)."""
    if not is_admin(user):
        # 404 rather than 403 so the admin surface isn't advertised
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return user
