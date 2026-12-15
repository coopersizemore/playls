"""Notice when a user removes PlayLS's access in Spotify.

users.spotify_revoked_at is set when Spotify rejects the refresh token (invalid_grant) and
cleared by the next login or successful refresh. The daily cron deletes accounts that stay
disconnected (Spotify's Developer Terms: delete within 5 days of a disconnect).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("spotify_revoked_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "spotify_revoked_at")
