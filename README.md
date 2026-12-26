# HomeAV on Docker

Self-hosted server for the HomeAV apps. The image is `ghcr.io/dxj-i/homeav-backend` (amd64 and arm64). Run all commands from this folder.

One backend serves **both apps**: the Apple TV app and the iPhone/iPad app sign in to the same server,
share accounts and profiles, and call the same `/api/v1` routes. Run one copy of it.

| File | Purpose |
| --- | --- |
| `docker-compose.yml` | The whole deployment in one file (optional media apps included) |
| `Dockerfile` | Multi-stage image: `runtime` (default) and `test` |
| `app_main.py` | Container entrypoint: mounts routes and the web UI, adds `/healthz`, `/readyz` and security headers |
| `auth.py` | Local account registration, login, JWT access tokens, refresh rotation and rate limiting |
| `.env.example` | Optional settings template |

## Before you start

- Docker Engine 24+ with the Compose plugin (`docker compose version`).
- The apps themselves are not containerised. Build the Apple TV and iPhone/iPad apps with Xcode (see each project's `README.md`).

## Quick start

One file is all you need. Put [`docker-compose.yml`](docker-compose.yml) in an empty folder (or paste it into your
NAS or Compose manager) and start it:

```bash
curl -fsSLO https://raw.githubusercontent.com/DXJ-I/homeav-backend/main/docker-compose.yml
docker compose up -d
curl --fail http://localhost:8000/healthz # {"status":"ok"}
```

There is nothing to fill in first. The login secret and Redis password are generated on the first start and kept in
the `homeav-secrets` volume. To connect Jellyfin, Navidrome or Seerr, fill in the lines under "Your media services"
in the compose file, or put the same names in a `.env` file next to it (see `.env.example`), then run
`docker compose up -d` again.

Redis is not published to the host. Only the backend container can reach it. User accounts and hashed refresh-token records persist in the `homeav-auth-data` Docker volume.

## Run the backend tests

```bash
docker build --target test -t homeav-backend-tests .
docker run --rm homeav-backend-tests
```

## Account registration and authentication

The backend implements:

- `POST /api/v1/auth/register` — creates a local account and returns an access/refresh token pair.
- `POST /api/v1/auth/login` — verifies credentials and returns a token pair.
- `POST /api/v1/auth/refresh` — rotates a single-use refresh token.
- `POST /api/v1/auth/logout` — revokes the supplied refresh token.
- `GET /api/v1/auth/me` — returns the authenticated account profile.
- `GET /api/v1/auth/config` — public capabilities (`registration_enabled`) so clients can hide *Create account*.

Every token pair also carries a `user` object (`id`, `username`). Set `HOMEAV_ALLOW_REGISTRATION=false` to close public sign-up; `register` then answers 403.

Registration usernames are 3–32 characters, case-insensitive for uniqueness, and limited to letters, numbers, dots, underscores and hyphens. Passwords must be 8–128 characters, include at least one letter and one number, and may not have leading/trailing whitespace. Passwords are stored with Argon2id hashes; raw passwords and raw refresh tokens are not persisted. Access tokens expire after 15 minutes, while refresh tokens expire after 30 days and rotate on use.

Authentication attempts are rate-limited using Redis shared across backend workers. If Redis is unavailable in production, authentication fails closed with HTTP 503. Development mode uses an in-memory limiter and is not suitable for multi-worker production deployments. SQLite data is persisted in the `homeav-auth-data` volume.

**Before public exposure:** use HTTPS, keep `HOMEAV_AUTH_SECRET` and `REDIS_PASSWORD` private and unique, restrict access to the Docker host/volume, and configure the reverse proxy to apply trusted-proxy handling. The app's current login/register requests match these endpoint contracts.

## Profiles and kids profiles

Each account holds up to `HOMEAV_MAX_PROFILES` (default 6) viewing profiles. The first is the **owner** profile, created automatically and named after the account.

| Route | Purpose |
| --- | --- |
| `GET /api/v1/profiles` | Profiles, the session's `active_profile_id`, `can_manage`, `max_profiles` |
| `POST /api/v1/profiles` | Create (owner profile only): `name`, `avatar`, `color`, `is_kids`, `maturity`, `allow_unrated`, `allow_music`, `allow_requests`, optional `pin` |
| `PATCH /api/v1/profiles/{id}` | Update; `pin` sets a four-digit PIN, `remove_pin: true` clears it |
| `DELETE /api/v1/profiles/{id}` | Delete (owner only; the owner profile can't be deleted). Ends that profile's sessions |
| `POST /api/v1/profiles/{id}/select` | Switch the session: `{pin?, refresh_token?}` → a new token pair for that profile |

Access tokens carry the profile (`pid` claim) and refresh tokens remember it, so limits are enforced server-side on every request. Tokens issued before profiles existed act as the owner. PIN attempts share the authentication rate limiter.

**Rules.** Only the owner profile can create and delete profiles or change content limits. Other adult profiles can change their own name, avatar, colour and PIN. Kids profiles can't change anything.

**Maturity levels.** `little_kids` (ratings up to age 6: G, U, TV-Y, TV-G), `older_kids` (up to 12: PG, TV-Y7, TV-PG, 12/12A), `teens` (up to 15: PG-13, TV-14, 15) and `all`. `content_policy.py` turns US, UK, Irish, Canadian, Australian, German, French, Dutch, Japanese and Brazilian ratings (with or without country prefixes) into ages. Episodes and seasons use the stricter of their own and their series' rating. Unknown or missing ratings count as unrated, which kids profiles hide by default.

**What a restricted profile gets.** Library pages are computed from a cached scan of the matching titles so totals and paging stay exact; next-up, history, similar and cast lists are filtered; details, seasons, episodes, playback, subtitles and download tickets answer 403 for blocked titles. With music off, every Navidrome route answers 403; otherwise tracks and albums tagged explicit (OpenSubsonic `explicitStatus`) are hidden. With requests off, every Seerr route answers 403. Kids profiles default to unrated off and requests off.

## Add the media stack (optional)

```bash
mkdir -p data/media data/music data/config/seerr
sudo chown -R 1000:1000 data/config/seerr     # Seerr always runs as UID 1000
# put films/series in data/media and music in data/music (or edit the paths in .env)
docker compose --profile media up -d
```

| Service | URL | First-run step |
| --- | --- | --- |
| Jellyfin | http://localhost:8096 | Create admin user, add `/media` as a library |
| Navidrome | http://localhost:4533 | Create admin user; it scans `/music` |
| Seerr | http://localhost:5055 | Sign in with Jellyfin, then connect Radarr/Sonarr if you use them |

## Everyday commands

```bash
docker compose ps                    # status and health
docker compose logs -f backend       # follow logs
docker compose down                  # stop (data in ./data is kept)
docker compose pull && docker compose up -d   # update HomeAV and Redis
```

## API and media-provider behavior

The service exposes authenticated Jellyfin, Navidrome and Seerr routes in `providers.py`, with Pydantic response envelopes for provider status and paginated library responses. Download and playback tickets are scoped to the authenticated account and media ID. Provider credentials remain server-side. Validate the configured provider identity and library permissions before exposing the service outside a trusted network.

## Connecting the app

- Use HTTPS for anything beyond your home network. Put a reverse proxy (Caddy, Traefik, nginx) in front of port 8000 and don't publish the backend directly to the internet.
- Plain `http://` works only on the local network (App Transport Security local-networking exception, on tvOS and iOS).
- In the app, enter the proxy's address on the sign-in screen, for example `https://media.example.com`.

## Configuration reference

| Variable | Default | Notes |
| --- | --- | --- |
| `HOMEAV_ENV` | `production` | `production` refuses to start without Redis. Use `development` only on a throwaway machine (in-memory tickets, single worker). |
| `HOMEAV_PORT` | `8000` | Host port for the backend |
| `HOMEAV_VERSION` | `latest` | Image tag to pull |
| `REDIS_PASSWORD` | none (required) | Redis password; generate randomly |
| `HOMEAV_AUTH_SECRET` | none (required) | JWT signing secret; use an independent random secret of at least 32 characters |
| `HOMEAV_AUTH_DB_PATH` | `/data/homeav-auth.sqlite3` | SQLite account/refresh-token database inside the persistent volume |
| `TZ`, `PUID`, `PGID` | `UTC`, `1000`, `1000` | Media stack only |
| `MEDIA_DIR`, `MUSIC_DIR`, `CONFIG_DIR` | `./data/...` | Media stack host folders |

## Troubleshooting

- A `secrets` container that shows as exited is normal: it only runs at startup.
- `RuntimeError: HOMEAV_REDIS_URL is required in production`: the backend started without Redis settings. Run via compose, not `docker run`.
- Seerr restart loop or permission errors: `chown -R 1000:1000 data/config/seerr`.
- Port already in use: change `HOMEAV_PORT`, or edit the host side of the `ports:` mapping.
- Backend marked unhealthy: `docker compose logs backend`.


## Connect the apps

The steps are the same on Apple TV, iPhone and iPad. Point every device at the same HomeAV address.


1. Deploy the backend and Redis, then verify `http(s)://YOUR-HOST:8000/healthz` returns exactly `{"status":"ok"}`.
2. In the app, enter the **HomeAV backend** address, for example `https://homeav.example.com` or `http://YOUR-SERVER-IP:8000` on a trusted local network. Do not enter the Jellyfin, Navidrome or Seerr address in the HomeAV server field.
3. Use the in-app connection check before signing in. Create/sign in with a HomeAV account; these credentials are separate from Jellyfin/Seerr credentials.
4. If using a reverse proxy, route `/healthz` and `/api/v1/*` to the HomeAV backend without stripping or rewriting the `/api/v1` prefix. Use HTTPS outside a trusted local network.
5. In a NAS or Compose manager, paste `docker-compose.yml` as a new project and start it. No `.env` is required.

A successful health check confirms the backend is reachable, not that Jellyfin, Navidrome and Seerr are configured: check `/api/v1/providers/status` (or the app's connection screen) for that.


## Provider API configuration

HomeAV exposes a single authenticated API for the Apple TV app, the iPhone/iPad app and the web app. Configure provider URLs as reachable **from inside the HomeAV backend container**, not as URLs only reachable from your phone. Existing `*_BASE_URL` environment names are supported as aliases for `*_URL`.

- **Jellyfin:** set `JELLYFIN_URL` (or `JELLYFIN_BASE_URL`) and preferably `JELLYFIN_API_KEY`. If you do not have an API key, set a dedicated service account using `JELLYFIN_USERNAME` and `JELLYFIN_PASSWORD`.
- **Navidrome:** set `NAVIDROME_URL` (or `NAVIDROME_BASE_URL`), `NAVIDROME_USERNAME`, and `NAVIDROME_PASSWORD`.
- **Seerr:** set `SEERR_URL` (or `SEERR_BASE_URL`) and `SEERR_API_KEY`. Seerr may authenticate human users through Jellyfin, but backend-to-Seerr API calls still need a Seerr API key; create/copy it from Seerr's settings.

The app clients and backend now share routes for Jellyfin library/search, Next Up, seasons, episodes and artwork; Navidrome search, albums, artists, album tracks and cover art; Seerr title search and request submission; and short-lived playback/download tickets. `/api/v1/providers/status` reports provider connectivity without exposing credentials.


## Radio and AudioMuse-AI (optional)

The two apps build radio differently, and the server supports both.

**Apple TV: server-built stations.** `POST /api/v1/providers/navidrome/radio` returns one batch of a
continuous station; the app asks for the next batch as the queue runs low. Body: `mode` (`for_you`, `song`,
`deep_cuts`, `genre`, `sonic`), optional `seed_song_id` and `genre`, `exclude` (song IDs already heard), the
profile's `recent_artist_ids` and `recent_genres`, and `size` (5-50). `GET /api/v1/providers/navidrome/radio/modes`
lists the stations and whether each is available.

**iPhone and iPad: stations mixed on the device** from these sources:

| Route | Returns |
| --- | --- |
| `GET /api/v1/providers/navidrome/library/songs?offset=&limit=` | The whole song library, with play counts and stars, in pages of up to 5,000 (cached 10 minutes) |
| `GET /api/v1/providers/navidrome/radio/random?count=&genre=` | Random songs |
| `GET /api/v1/providers/navidrome/songs/{id}/similar` | Navidrome's similar songs (`getSimilarSongs`) |
| `GET /api/v1/providers/navidrome/artists/{id}/radio` | Similar artists' songs (`getSimilarSongs2`), topped up with the artist's top songs |
| `GET /api/v1/providers/navidrome/songs/{id}/sonic` | Songs that *sound* alike, from AudioMuse-AI, with similarity scores |
| `POST /api/v1/providers/navidrome/songs/{id}/scrobble?submission=` | Records a play in Navidrome, so play counts reflect HomeAV listening |

`GET /api/v1/providers/audiomuse/status` (and an `audiomuse` row in `/api/v1/providers/status`) tells both apps
whether sonic matching is available.

**AudioMuse-AI needs no HomeAV settings** when Navidrome is already connected to it through the
[AudioMuse-AI Navidrome plugin](https://github.com/NeptuneHub/AudioMuse-AI-NV-plugin). Both apps' sonic stations try,
in order: Navidrome's `getSonicSimilarTracks` (the plugin's sonic-similarity endpoint), then Navidrome's similar-songs
agents (`getSimilarSongs2` for Apple TV, `getSimilarSongs` for iOS), which AudioMuse-AI answers when `audiomuseai` is
first in `ND_AGENTS`. Set `AUDIOMUSE_URL` (and `AUDIOMUSE_API_TOKEN` if your AudioMuse-AI needs one) only to call
AudioMuse-AI's own API directly; `HOMEAV_AUDIOMUSE_MODE` is `auto` (default), `navidrome`, `direct` or `off`.

## Whole-library catalogue (AI recommendations)

`GET /api/v1/providers/jellyfin/catalog` returns every film and series the profile may watch, with the viewer's
played/favourite state, cached for 10 minutes and filtered for restricted profiles. One route, two shapes:

- **No `offset`/`limit` (Apple TV):** the whole library in one response as compact rows (title, type, year,
  up to four genres, rating, play state) with no artwork.
- **With `offset` and/or `limit` (iPhone/iPad):** pages of up to 5,000 full cards (artwork, overview trimmed to
  400 characters, runtime, date added) plus the same play state, with `total` and `start_index` for paging.

`GET /api/v1/providers/jellyfin/items-by-ids?ids=a,b` returns full cards for the titles the AI picked.

## Python environment

- Supported Python: **3.12 and 3.13** (`requires-python = ">=3.12,<3.14"`). The production image is pinned to Python 3.12 for reproducible deployment.
- Runtime dependencies are declared in `pyproject.toml` and `requirements.txt`; development tooling is in `requirements-dev.txt`.
- Direct local run: `python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt && cp .env.example .env && uvicorn app_main:app --reload`.
- API docs are served at `/docs` when the server is running. Provider responses use Pydantic response envelopes; ticket responses are typed in `backend_downloads.py`.
- Current downloads are authenticated, range-aware streaming proxies; they do not create server-side download jobs. A Celery-style queue would only be added alongside a real persistent download-to-disk workflow, not layered onto streaming endpoints with a misleading job state.


## Persistent background download jobs

The API exposes authenticated server-side jobs at `/api/v1/providers/download-jobs`:

- `POST /api/v1/providers/download-jobs/{media_id}` schedules a Jellyfin item or `music-{song_id}` download and returns `202 Accepted`.
- `GET /api/v1/providers/download-jobs` lists jobs owned by the authenticated HomeAV account.
- `GET /api/v1/providers/download-jobs/{job_id}` returns progress and terminal status.
- `DELETE /api/v1/providers/download-jobs/{job_id}` requests cancellation.
- `GET /api/v1/providers/download-jobs/{job_id}/file` streams the completed file to its owner.

Jobs run in a bounded worker pool, persist status in SQLite, enforce per-user active-job and maximum-file-size limits, and write into the persistent `/data/downloads` volume. Jobs interrupted by a backend restart are marked failed rather than reported as resumable. Configure `HOMEAV_MAX_DOWNLOAD_JOB_BYTES` and `HOMEAV_MAX_ACTIVE_DOWNLOAD_JOBS_PER_USER` to tune limits. The existing client-side background URLSession offline downloads remain independent of this server-side queue.

## Configuration reference

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOMEAV_ENV` | `development` (`production` in Compose) | Production requires `HOMEAV_AUTH_SECRET` and `HOMEAV_REDIS_URL`, disables `/docs` |
| `HOMEAV_AUTH_SECRET` | – | JWT signing secret, 32+ random characters |
| `HOMEAV_ALLOW_REGISTRATION` | `true` | Allow public account creation |
| `HOMEAV_MAX_PROFILES` | `6` | Viewing profiles per account (1–12) |
| `HOMEAV_MAX_STREAMING_BITRATE` | `120000000` | Bit/s ceiling used by the *Auto* quality preset |
| `HOMEAV_DIRECT_PLAY` | `true` | Direct play: MP4/M4V/MOV files with H.264/HEVC (hvc1) video and AAC/AC-3/E-AC-3/ALAC/MP3 audio are streamed as the original file with byte ranges, with no transcode session. Everything else (MKV, DTS/TrueHD, lower quality presets, alternate audio, burned-in subtitles) goes to Jellyfin's HLS remux/transcode. If a direct file fails on the device, the app switches to HLS automatically. |
| `HOMEAV_PLAYBACK_TTL_SECONDS` | `21600` | Lifetime of playback links (must outlast a film) |
| `HOMEAV_MAX_DOWNLOAD_JOB_BYTES` / `HOMEAV_MAX_ACTIVE_DOWNLOAD_JOBS_PER_USER` | 50 GiB / 3 | Server-side download-job guardrails |
| `JELLYFIN_BASE_URL`, `JELLYFIN_API_KEY` (or `JELLYFIN_USERNAME` + `JELLYFIN_PASSWORD`), `JELLYFIN_USER_ID` | – | Jellyfin connection; the user id is optional |
| `NAVIDROME_BASE_URL`, `NAVIDROME_USERNAME`, `NAVIDROME_PASSWORD` | – | Navidrome connection |
| `SEERR_BASE_URL`, `SEERR_API_KEY` | – | Seerr connection |

## Download and playback tickets

`POST …/download-token` (account JWT required) returns a short-lived ticket bound to that account and title. The ticket is then presented to `GET /api/v1/providers/downloads/{id}` as `Authorization: Bearer <ticket>` or `X-Playback-Token`; it is **not** an account token and the download route needs no other credential. Playback links (`…/playback-token`) work the same way but live for hours so a whole film can play.

Run a single backend process (the default `uvicorn` command): provider login sessions and download jobs are held in process memory, while tickets and rate limits are shared through Redis.
