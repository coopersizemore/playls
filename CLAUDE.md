# PlayLS

Spotify "lazy susan": a rotation wraps a playlist the user owns, and songs come due for keep/skip/remove review every N days. Product spec: [mvp.txt](docs/mvp.txt), annotated with what's deferred or scrapped. **Owner decisions and semantics (source of truth, due-date math, batched removals, data model): [DESIGN.md](docs/DESIGN.md).** Phased build plan: [PROJECT_STATUS.md](docs/PROJECT_STATUS.md). Known Spotify ↔ PlayLS edge cases and latency tradeoffs: [SYNC_RISKS.md](docs/SYNC_RISKS.md) (read it before changing sync). The owner knows the product well, so don't explain it back; focus on the code.

Status: Phase 1 (core rotation loop) built Nov 2026. The architecture is settled (Supabase + Vercel + Spotify OAuth), so build within it. Scope is Spotify only, personal use (at most 5 users). Apple Music is out of scope (owner decision, 2026-11-27): its API can't remove tracks from library playlists. Keep the `provider` columns (demo accounts use `provider = 'demo'`), but build no provider abstraction.

## Layout
- `back-end/rest_api/` — FastAPI. Run from `back-end/` as `python -m rest_api.app` (port 8000). Package uses a mix of relative (`..`) and absolute (`rest_api.`) imports, so it only works from `back-end/` as the CWD.
  - `views/` routers: `auth`, `user`, `rotation`, `spotify`, `restock`, `admin`, `cron` (all mounted in `app.py`).
  - `services/auth_service.py` — Spotify OAuth + app session (JWT via python-jose, HS256, 7 days, in an httpOnly cookie). `get_current_user_from_token` is the auth dependency (cookie + CSRF check).
  - `services/spotify/spotify_service.py` — thin httpx wrapper over the post-Feb-2026 Spotify API. Raises `SpotifyAPIError` (an `HTTPException` carrying `upstream_status`); on a 401 it force-refreshes the token and retries once.
  - `services/rotation_logic.py` — pure rules: due-date math (interval in hours; optional per-rotation grace period; NULL `added_at` = unknown), parsing playlist items, queue order. No DB/network; unit-tested.
  - `services/sync_service.py` — `flush_pending_removals` and `sync_rotation` (snapshot short-circuit, diff against `rotation_track`). Skips the diff if items come back but none parse, so a response-shape change can't mark everything removed. Applies additions only when the items read don't match page 1's `total`, and confirms an empty read (with active rows) with a second read. Re-checks the snapshot after a full read; if it changed mid-read, applies additions only. `sync_claim` (a 60 s lease on `rotation.sync_claimed_until`) must wrap every sync and every PlayLS write to a playlist (`try_sync`, flush, remove-unplayable, restock add and `maintain` already take it). Writes go through `write_adopting_snapshot`, which stores Spotify's returned snapshot when the rows were in sync just before. Manual rotations reuse a sync from the last 2 minutes if it happened after the app was last shown (`recently_synced`); see DESIGN.md, "Sync shortcuts and guards".
  - `services/db/rotation_service.py` — rotation CRUD, summaries/due counts, queue (daily limit via `_todays_activity` over `review_event`), `apply_review`, history. `try_sync` is the best-effort wrapper routes use (returns `sync_ok`).
  - `services/preferences.py` (pure): tweakable behavior. It holds the defaults and allowed choices, and resolves each value as rotation override → account setting (`users` columns) → default. Use `prefs.for_rotation(rotation, name)`, `prefs.account(user, name)` and `prefs.review_limit(rotation)` rather than constants. Rules are in DESIGN.md, "Preferences".
  - `services/restock_logic.py` (pure: bring-back weights, suggestion scoring, weighted sampling, blending) and `services/restock_service.py` (the deck sources, including Rediscover from listening history, the suggestion cache, add / Not now, pick creation). Rules are in DESIGN.md, "Restock".
  - **Auto rotations** (`rotation.kind = 'auto'`, DESIGN.md "Auto rotations"):
    - `services/auto_rotation_logic.py` (pure): who leaves, the leaving schedule, the source mix, the 4-week return cooldown.
    - `services/auto_restock_service.py`: `maintain` rotates out and restocks to `target_size`; `run_all` is the cron.
    - `rotation_service.try_sync` runs `try_maintain` after every successful sync of an auto rotation.
    - Due-related code branches on `kind` through `due_dates` / `_due_now` (for auto, "due" means leaving at the next rotation).
  - **Listening history** (DESIGN.md "Listening history"):
    - `services/listening_logic.py` (pure): parsing plays, gap detection, the window (two intervals, 21–90 days), heavy / few-plays rules, the queue nudge, the top-X% shield.
    - `services/listening_service.py`: `capture` (latest 50 plays plus daily top tracks; throttled to 15 min per user, never raises via `safe_capture`), `capture_all` (cron), import, retention `purge`, and the stats readers. `for_rotation(rotation, rows, now)` is cached per request in `request_context.memo`.
    - `services/listening_reports.py`: plays around history events, the daily digest, restock outcomes and the monthly recap.
    - Tables `play_event`, `listening_gap`, `top_track`. Turning listening off deletes them for that user (`set_enabled`).
    - `rotation_service.due_dates` / `_due_now` apply `heavy_listening_review`. Auto rotations get `auto_listening_args` (holds and the top-X% shield).
  - **Demo mode** (`/demo`, DESIGN.md "Demo mode"):
    - Demo accounts are `users` rows with `provider = 'demo'`.
    - `services/demo/demo_spotify.py`: `DemoSpotify`. `SpotifyService` routes demo users' calls to it by method name, with no network. A demo playlist is the rotation's own rows.
    - `services/demo/demo_listening.py`: a demo account's seeded listening history (demo accounts never capture).
    - `services/demo/demo_service.py`: start and seed, skip-ahead (`users.demo_clock_offset_hours`, applied by `clock.utcnow()` through the request context; `real_utcnow()` ignores it), end, and the 24-hour purge.
    - `services/demo/catalog.json`: built once with `scripts/build_demo_catalog.py`.
    - New Spotify calls need a `DemoSpotify` method and an entry in `_DEMO_ROUTED`.
  - **Monitoring** (docs/MONITORING_PLAN.md):
    - `services/telemetry.py`: the opt-in capture, consent, and the 6-month purge.
    - `services/health.py`: per-request health rows written by the middleware, with `health.count(name)` counters.
    - `services/analytics_service.py`: pure aggregation for `GET /admin/stats`.
    - Tables: `analytics_event` (per user, cascade-deleted) and `health_event` (no user).
    - Tests disable health writes with an autouse fixture; use the `health_db` fixture to test them.
    - 4xx responses other than 429 are never sampled (only kept when they carry counters), so anonymous traffic can't grow `health_event`.
  - `database/models/*` — SQLAlchemy: `UserDB`, `RotationDB`, `RotationTrackDB`, `ReviewEventDB`, `CuratedPickDB`, `RestockFeedbackDB`, `SuggestionCacheDB`, `PlayEventDB`, `ListeningGapDB`, `TopTrackDB`. `models/*` are the Pydantic schemas (`extra="forbid"` on request bodies).
  - `database/config.py` connects to **Supabase Postgres** via `DATABASE_URL` (psycopg 3, `NullPool`, `prepare_threshold=None` for the transaction pooler). The user table is `users` (`user` is reserved in Postgres).
  - `database/encryption.py` — `EncryptedText` (Fernet, `TOKEN_ENCRYPTION_KEY`) for the Spotify tokens.
  - `request_context.py` — per-request state set by `RequestContextMiddleware`:
    - the `Server-Timing` header (total, Spotify and DB time, plus DB connections); requests over 1.5 s are logged with the breakdown;
    - one shared httpx client for every Spotify call in a request (connection reuse);
    - a lock so concurrent 401s refresh the token once;
    - `visible_since`, from the frontend's `X-Visible-For` header (ms since the app was last shown).
  - `clock.py` — `utcnow()`. All timestamps are **naive UTC**; use it instead of `datetime.utcnow()`.
- `back-end/alembic/` — migrations. Run `alembic upgrade head` from `back-end/` (with `.venv`). Local and prod share the DB, so a migration applies to prod. New tables must `ENABLE ROW LEVEL SECURITY` in their migration (no policies; this blocks Supabase's Data API). `alembic check` verifies models match migrations.
- `playls_front_end/` — CRA (react-scripts 5), React 19, MUI 7 (`Grid` uses the `size` prop), react-router 7, axios. Pages in `src/components/`, mobile-first and styled after the owner's Figma wireframes (light theme in `src/theme.js`: IBM Plex Mono text, Roboto controls, green `#7ED34E`, loaded from Google Fonts in `public/index.html`):
  - **Home**: rotation cards with only Rotate (Review for auto rotations) and Restock. Tapping a card opens the rotation. Creating a rotation happens here. It renders stored data (`?sync=false`), then syncs each rotation with its own `GET /rotation/{id}` in parallel ("Checking Spotify…"). Auto cards stay locked until their sync finishes.
  - **RotationPage** (`/rotation/:id`): cover, stats, tiles (Rotate with the due badge, Restock, Spotify link, Settings menu with edit / review all / reset / remove unavailable / delete), and Current songs / History tabs (`?tab=history`). `History.js` exports the embeddable `HistoryList`; its old route redirects to the tab.
  - **Listening.js**: shared listening wording (badges for Review, play counts for lists, window labels). `AuthContext` calls `POST /user/me/listening/capture` when the app opens or becomes visible.
  - **Recap** (`/rotation/:id/recap`, lazy-loaded): one month of a rotation, with a chart and a table view (`@mui/x-charts`).
  - **Review**: a `SwipeCard` (pointer events, no library; right = keep, left = remove, flies off in that direction, also triggered by buttons and keys) with album art, the days-since stat, and a compact Spotify embed.
  - **Restock**: the same swipe card for its decks.
  - **AdminStats** (`/admin/stats`, lazy-loaded): the monitoring dashboard. It uses `@mui/x-charts` with the validated palette in the file; every chart has a table view. `src/telemetry.js` (`startSession`) times Review and Restock decisions, but only when `user.analytics_consent` is true.
  - **Settings** and **AdminPicks**. Settings has Appearance, Reviewing (the daily limit, plus a collapsed "More options"), Restocking (collapsed), Listening (the on/off switch, status and the export import) and blocked songs; choices save on tap. A rotation's Edit dialog has its own collapsed "More options" with "Default (…)" chips. The shared chips and option lists are in `SettingsControls.js` and mirror `preferences.py`.
  - **Help** (`Help.js`): a 5-step guide opened from the **?** in the top bar. Home also opens it automatically for an account with no rotations that hasn't seen it in this browser (localStorage `playls.helpSeen.<userId>`).
  - **Light / dark mode**: `src/colorMode.js` (`ColorModeProvider`, `useColorMode`). The preference (light / dark / system) is kept in localStorage. Use `src/storage.js` (`readStored` / `writeStored`) for any localStorage access, since it can throw. Toggle it from the ☰ menu or Settings → Appearance. Use theme tokens (`placeholder.main`, `surface.main`, `background.*`, `text.*`), never hex colors, except `ON_GREEN` text on green surfaces.
  - **Loading states** use shaped skeletons from `Skeletons.js`, not spinners.
  - **Demo** (`src/demo.js`, `components/Demo.js`):
    - When the path starts with `/demo`, the router uses `basename="/demo"`, and `api.js` sends `X-PlayLS-Demo` on every request.
    - Home shows `DemoLanding`, and `Layout` shows `DemoBanner` (time left, Skip ahead a day, End demo).
    - Demo-only UI branches on `IS_DEMO`.
  - `RotationDialogs.js` holds the create / edit / reset / remove-unavailable / delete dialogs plus `IntervalPicker` and `formatInterval`.
  - Shared chrome, `RequireAuth` and date helpers in `Layout.js`; API calls in `src/api.js` (`api.*`, `flushOnExit`, `errorMessage`). Auth state in `src/contexts/AuthContext.js` (asks `GET /api/auth/me` on load; it never sees a token).
- Root `start-*.bat`/`.sh` launch the dev servers.

## API (all under /api)
- `GET /user/me/rotations` (syncs each rotation; `?sync=false` skips) → summaries with `due_count`, `ready_today`, `reviewed_today`, `daily_limit`, `active_count`, `pending_removal_count`, `next_due_at`, `sync_ok`.
- `GET|PUT /user/me/settings`: `review_limit` (int 1–1000 | null = no limit; default 50), `super_keep_multiplier`, `skip_hold_days`, `review_order` (`listening` default, `overdue`, `oldest`, `shuffle`), `heavy_listening_review` (`inform` | `less_often` | `never`), `default_interval_hours`, `deck_size`, `discovery_percent`, `not_now_percent`, `bring_back_recovery_days` and `listening_enabled` (false deletes the listening history). PUT changes only the fields sent; null resets one to its default.
- Listening: `POST /user/me/listening/capture` (best effort, `{added}`), `GET /user/me/listening` (status), `POST /user/me/listening/import` `{rows: [...]}` (Extended streaming history, or the account-data `StreamingHistory_music` files: no URI, so a placeholder `k:` id resolved by Rediscover; at most 5,000 rows per request; 400 in the demo, 409 when listening is off). `GET /rotation/{id}/listening?days=&tz_offset=` gives daily digests, and `GET /rotation/{id}/recap?month=YYYY-MM&tz_offset=` the monthly recap. Tracks, queue and history items carry an optional `listening` object; history keeps/removals add `plays_before` / `plays_window_hours` / `plays_since`.
- Daily-limit endpoints take `tz_offset` (JS `getTimezoneOffset()`, minutes) so "today" is the user's local day. The frontend sends it automatically from `api.js`.
- `POST /rotation/` `{playlist_id?, name?, description?, interval_hours, grace_period, kind?, target_size?, rotate_percent?, liked_songs?}`: wraps an owned/collaborative playlist, or creates a private one via `POST /me/playlists` when `playlist_id` is omitted. Then runs the initial sync. `kind: "auto"` requires no `playlist_id`; it defaults to 50 songs, 20% and weekly, and the initial sync fills it. `liked_songs: true` wraps the user's Liked Songs instead (one per user, manual only, needs `user-library-modify`, at most 5,000 songs; removals unlike, restock adds like; see DESIGN.md "Liked Songs rotations").
- Demo: `POST /demo/start` (no session; sets `playls_demo_session`; 503 when full or the catalog is missing), `POST /demo/skip-ahead` and `POST /demo/end` (demo accounts only; others get 404). `/auth/me` adds `is_demo`, `demo_expires_at` and `demo_days_ahead`.
- `GET /cron/auto-restock` (Vercel Cron; `Authorization: Bearer $CRON_SECRET`, 404 when unset): captures everyone's listening, syncs and maintains every auto rotation, and runs the retention purges.
- `GET|PUT|DELETE /rotation/{id}`, `GET /rotation/{id}/queue[?more=true | ?all=true]` (syncs, then today's batch: `{tracks, due_count, daily_limit, reviewed_today, remaining_after_batch, limit_reached}`), `/tracks` (adds `times_kept` and `last_reviewed_at`, computed from `review_event`; the Current songs tab sorts client-side by due/leaving date, date added, last reviewed, title or times kept, with ties broken by title), `POST /rotation/{id}/review` `{track_id, action: keep|super_keep|skip|remove|undo}`, `POST /rotation/{id}/flush`, `GET /rotation/{id}/history?filter=all|removed|kept|skipped|rotated|reviews&limit=&offset=` (newest first, filtered on the server; `X-Total-Count` gives the match count. History shows pages of 25 and groups each page into review sessions, splitting at gaps of more than 30 minutes), `POST /rotation/{id}/reset-due`, `GET /rotation/{id}/unplayable` (force-syncs), `POST /rotation/{id}/remove-unplayable`.
- `GET /spotify/playlists` (flattened, with `rotatable`/`rotation_id`), `GET /spotify/search` (limit ≤ 10).
- Restock, under `/rotation/{id}/restock/`: `GET deck/{bring_back|picks|suggested|rediscover}[?refresh=true]` → `{source, items, missing_scopes}` (cards carry an optional `listening`); `GET outcomes` (adds in the last 90 days and whether they've been played); `GET search?q=&offset=`; `POST add`, `POST skip`, `POST undo` (the latest add or Not now on that song; an add is taken back out of the playlist and the row restored from `restock_feedback.previous_state`) and `POST block` ("stop suggesting") with `{track_id, source}`. Blocks are listed and undone via `GET /user/me/blocked-songs` and `DELETE /user/me/blocked-songs/{track_id}`.
- Admin (accounts in `ADMIN_SPOTIFY_IDS`; others get 404): `GET|POST /admin/picks`, `PUT|DELETE /admin/picks/{id}` (PUT edits note and dates; the window is `[starts_at, ends_at)`, and the admin page sends whole local days with the end date inclusive). `GET /admin/stats?days=7|30|90|180&kind=all|manual|auto` returns the monitoring dashboard's aggregates. `/auth/me` returns `is_admin`, `missing_scopes` and `analytics_consent`.
- Usage analytics (opt-in): the review and restock POST bodies take an optional `telemetry` object, which is parsed leniently and dropped if invalid. `POST /user/me/telemetry/session-end` takes `{session_id, surface, ended, ...}`. `PUT /user/me/settings` takes `analytics_consent` (false also deletes that user's rows).

## Routing and deployment (Vercel services)
- Root [vercel.json](vercel.json) defines two services: `api` (`back-end`, entrypoint `rest_api.app:app`) and `web` (`playls_front_end`, CRA with an SPA fallback). `/api` and `/api/*` route to `api`; everything else goes to `web`. There are no service bindings, because no service calls another server-side.
- Vercel passes the **full path** through, so all FastAPI routers are mounted with the `/api` prefix in `app.py`. New routers must be mounted the same way.
- The frontend always calls the relative `API_BASE = '/api'` (`src/api.js`). Never hardcode a backend host.
- Python is **3.12** (`back-end/.python-version`). `vercel dev` needs 3.12+, and on this Windows machine `python`/`python3` resolve to the Microsoft Store 3.11. In multi-service mode `vercel dev` only uses a venv at **`back-end/.venv`** (or `back-end/venv`); if none exists it creates one with that 3.11 and fails installing `vercel-runtime`. Keep `back-end/.venv` on 3.12 (`<Python312>\python.exe -m venv back-end/.venv`), and don't activate a venv before running `vercel dev`. `vercel dev` on Windows needs Developer Mode (the CLI creates symlinks).
- Local dev: `vercel dev` (single origin on :3000, the preferred option), or `npm start` plus `python -m rest_api.app`. The second option relies on the CRA `proxy` in `package.json` and needs `FRONTEND_URL` and an `SPOTIFY_REDIRECT_URI` on :8000 (see `env.example`).
- Env vars (see `back-end/env.example`):
  - Required: `DATABASE_URL`, `SECRET_KEY` (32+ chars; published placeholders are rejected), `TOKEN_ENCRYPTION_KEY` (must match everywhere sharing the DB). The app refuses to start without these. Also `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, and `SPOTIFY_REDIRECT_URI` (must end in `/api/auth/callback` and match the Spotify dashboard).
  - Optional: `DEMO_MAX_ACTIVE` (default 100), `DEMO_MAX_PER_CLIENT` (live demos per IP, default 3), `ADMIN_SPOTIFY_IDS` (comma-separated Spotify user IDs that can curate picks), `CRON_SECRET` (enables the daily auto-rotation cron), `FRONTEND_URL` (empty means same origin, so the post-login redirect is the relative `/`), `ENABLE_API_DOCS` (Swagger at `/api/docs`, off by default), `SQL_ECHO`.

## Security model (keep it this way)
- Every `/api/user/*`, `/api/rotation/*` and `/api/spotify/*` route requires the session cookie (`playls_session`, httpOnly, SameSite=Lax, path `/api`). There's no Bearer-header auth. Non-GET requests also need an `X-Requested-With` header (CSRF), which `src/api.js` sets on axios globally and on the `keepalive` flush. Routes fetch rotations with `rotation_service.get_owned_or_404`, so other users' rotations return 404.
- `owner_id`, `id`, `created_at` and other server-managed fields can't come from request bodies: request schemas use `extra="forbid"` (422).
- There's no route that lists users or returns `UserDB` rows. Those rows contain Spotify tokens, so never return them directly.
- OAuth `state` is round-tripped in an httpOnly `spotify_oauth_state` cookie (path `/api/auth`) and checked on callback. Scopes are the four playlist scopes plus `user-top-read`, `user-read-recently-played` and `user-library-read` (for suggestions). `user-library-modify` (Liked Songs rotations) is also requested, but left out of `/auth/me`'s `missing_scopes`. Granted scopes are stored in `users.granted_scopes`. Requests that need a missing scope are skipped, never failed.
- Spotify tokens are encrypted at rest (`EncryptedText`).
- Demo requests send `X-PlayLS-Demo: 1` and use the `playls_demo_session` cookie (a JWT with a `demo` claim). The auth dependency accepts each cookie only for its own kind of account (demo or real). A demo account is never an admin, and it can't create Liked Songs rotations or opt into analytics.
- Errors from Spotify and unexpected exceptions are logged server-side; clients get generic messages (502/429; `httpx.HTTPError` → 502 via a handler in `app.py`). Don't put `str(e)` or upstream response bodies in `detail`.
- `vercel.json` sets nosniff, frame-deny, referrer and permissions headers. There's no CSP yet, because the CRA inline runtime chunk and MUI's inline styles need care (and Review embeds `open.spotify.com` iframes).

## Auth flow
Frontend `GET /api/auth/login` → redirects to Spotify → Spotify redirects to `/api/auth/callback` → backend checks `state`, upserts the user (encrypted Spotify tokens in `users`), sets the `playls_session` cookie, and redirects to `FRONTEND_URL/` → `AuthContext` calls `/api/auth/me`. Failures redirect to `/login?error=auth_failed`. `POST /api/auth/logout` clears the cookie. Spotify access tokens refresh automatically in `ensure_valid_spotify_token`.

## Known gaps (verify before relying on these)
- Sessions can't be revoked server-side before their 7-day expiry (logout only clears the cookie). There's no rate limiting.
- Undo (`action: undo`) reverts the track's most recent keep, skip or remove by deleting that `review_event`; a keep's previous `last_kept_at` is stored on the event. A removal can only be undone while it's still pending (before the flush), otherwise 409. Older `undo` rows from before 0006 still exist and count −1 toward the daily tally.
- Concurrent syncs of one rotation are serialized by the sync claim. A request that can't get it within 10 s reads stored data instead of syncing. A restock add in that case returns 409.
- Redirect URIs must be HTTPS or `http://127.0.0.1` (`localhost` isn't allowed).

## Spotify API constraints (Development Mode, after Feb 2026)
This app is in Development Mode: max 5 allowlisted users per Client ID, and the owner needs Premium. Extended quota is effectively unavailable. Build against the post-Feb-2026 API (changelog: developer.spotify.com/documentation/web-api/references/changes/february-2026):
- Playlist items are read with `market=from_token`. Every track then carries `is_playable` (with `restrictions.reason`, e.g. `market`). Spotify may also **relink** a track to a playable version with a different `id`, giving the original in `linked_from`. The parser keys on `linked_from` (the version actually in the playlist, and the URI to remove), so relinked tracks aren't treated as removed and re-added. Verified on a real 550-track playlist: 60 were relinked and 6 were unplayable.
- Playlist items: `GET|POST|DELETE /playlists/{id}/items` (the `/tracks` versions were removed). Items pages max out at **50**; add/remove take at most **100** URIs per request. The removal body is `{"items": [{"uri": ...}]}`. Response fields are renamed (`tracks` → `items`, `track` → `item`; parsing accepts both). Contents are only returned for playlists the user **owns or collaborates on**.
- Create playlist: `POST /me/playlists` (`POST /users/{id}/playlists` was removed).
- `GET /me/playlists` still works (item count is `items.total`; `tracks.total` is deprecated). `GET /users/{id}/playlists` was removed.
- `/me` no longer returns `email`, `country` or `product`.
- Search `limit` is max 10 (default 5), so paginate. Artist top tracks, batch "several" lookups, browse/new releases and `popularity` are gone. Per-type save endpoints moved to `/me/library`.
- Quota is shared across every Client ID on the developer account. Quota errors come back as 429 with `"reason": "QUOTA_EXCEEDED"`. `make_spotify_request` retries 429s whose `Retry-After` is 5 s or less (at most 2 retries, 8 s per request). Quota errors and longer pauses raise `SpotifyAPIError(429)`, which passes `Retry-After` on to the client.

## Out of scope (owner decisions; see DESIGN.md)
Don't build these: live skip detection (skips appear only from an imported Extended Streaming History), social or collaborative features, rotating playlists the user doesn't own, notifications. Restock and curated picks are built (see DESIGN.md).

## Recommendations are backlogged (owner decision)
Spotify's recommendation endpoints are gone. "For you" (restock) is the interim scorer, built from the user's own listening signals plus searches. A fuller recommendation system that doesn't depend on Spotify is still backlog, so don't expand "For you" into one without asking.

## Deployment target
Personal/demo scope: one Supabase project, one Spotify app, Vercel production at `https://playls.coopersizemore.dev` (DNS at Cloudflare; `playls.vercel.app` 308-redirects there), and local dev with `vercel dev` (local and prod share the database). See [DEPLOYMENT_PLAN.md](docs/DEPLOYMENT_PLAN.md).

## Testing
`cd back-end && .venv/Scripts/python -m pytest` (install `requirements-dev.txt`, which adds pytest and ruff; `requirements.txt` is what Vercel installs). Lint with `.venv/Scripts/python -m ruff check .` (config in `back-end/ruff.toml`; pytest settings in `back-end/pytest.ini`). **Never add a `back-end/pyproject.toml`**: Vercel then installs dependencies from it instead of `requirements.txt`, deploys with no packages, and every API route fails with `FUNCTION_INVOCATION_FAILED` (this happened on 2026-11-24). `tests/conftest.py` sets dummy env vars before importing the app and provides fixtures: an in-memory SQLite `db`, a `FakeSpotify` (monkeypatched onto `SpotifyService`), and an authenticated `client`. So tests need no Supabase, `.env` or network. Shared helpers live in `tests/helpers.py`: payload builders `spotify_item`/`track_object`, and `make_rotation`, `review`, `restock_action`, `count_calls`, `set_account`, `create_auto` and so on. Test files import from `helpers`, never from `conftest` or from each other. CI: `.github/workflows/backend.yml` runs ruff and pytest (Python from `back-end/.python-version`, deps from `requirements-dev.txt`) on every push to `main`. It needs no secrets, so keep the tests hermetic. `.github/workflows/frontend.yml` runs `npm ci` and then `npm run build` on Node 22 with `CI=true`, so ESLint warnings fail it. Keep the frontend warning-free. Files: `test_auth.py` (security), `test_rotation_logic.py` and `test_restock_logic.py` (pure rules), `test_rotation_flow.py` and `test_restock_flow.py` (end to end through the API), `test_auto_rotation.py` (auto rotation rules and flow, including the cron), `test_latency.py` (Server-Timing, concurrent pages, the refresh guard, the mid-read snapshot check, recent-sync reuse), `test_sync_claim.py` (the sync claim, stored write snapshots, 429 retries), `test_preferences.py` (resolving settings and each one's effect), `test_demo.py` (demo accounts against a synthetic catalog, with the network blocked), `test_listening.py` (listening capture, import, stats, digest, outcomes, Rediscover, recap) and `test_listening_behavior.py` (queue order, the heavy-songs setting, auto holds, Bring back weights). Helpers `played_entry`, `add_plays` and `cover_history` build listening history. There are no frontend tests; verify the frontend with `npx react-scripts build` (from `playls_front_end/`).

## Working notes
- Project skills in `.claude/skills/`:
  - `playls-ship-check`: pre-push and post-deploy checks, and the Vercel traps.
  - `playls-sync-safety`: rules for any Spotify read or write path.
  - `playls-add-setting`: the preferences recipe.
  - `playls-add-metric`: dashboard metrics under the consent rules.
  - A general `spotify-web-api` skill lives in the user's `~/.claude/skills/`.
- `back-end/.env` holds real secrets. Never print or commit it.
- Docs live in `docs/`; this file must stay at the repo root so Claude Code auto-loads it.
- Every model must be imported in `database/models/__init__.py`, or `relationship()` string lookups fail at runtime.
