# Games

Web platform for small online games. The first implemented game is two-player
long backgammon.

The app is a Django project with server-rendered pages, a browser-side board UI,
Docker packaging, SQLite persistence, and GitHub Actions for test/release/deploy.

## Implemented Games

- Long backgammon: online two-player game with lobby, joining, rolling dice,
  legal moves, undo during unfinished turns, bearing off, win detection, and
  player stats foundation.

## Requirements

- Python 3.14
- `uv`
- Docker and Docker Compose for containerized runs

## Quick Start

```bash
make install
make migrate
make run
```

The local non-Docker app uses SQLite at `.data/db.sqlite3` by default.

Open:

```text
http://127.0.0.1:8000/
```

## Docker Run

Create `.env` from the template:

```bash
make env
```

For production-like local Docker, set `DJANGO_SECRET_KEY` in `.env`. Then run:

```bash
make run-in-docker
```

Docker stores the SQLite database on the host in:

```text
.data/db.sqlite3
```

The host directory `.data` is mounted into the container as `/app/.data`.
On Linux hosts this directory must be writable by UID/GID `1010`, the non-root user
used by the container.

## Realtime Game State

Active game boards use WebSockets for realtime state updates. Player actions
still go through the existing HTTP POST endpoints, so the game rules remain
centralized in the Django views and services. After a successful action commits,
the backend publishes a lightweight update event to the game WebSocket group.
Each connected browser then serializes and receives state for its own viewer,
which matters because controls and legal moves are player-specific.

The browser opens a WebSocket connection to:

```text
/ws/games/<game_id>/
```

The HTTP state endpoint remains available:

```text
/games/<game_id>/state/
```

The frontend uses that endpoint for initial sync and as a fallback. It sends
periodic WebSocket heartbeat pings and treats either `pong` or `game_state`
messages as proof that the realtime channel is healthy. If the socket cannot
connect, closes, or stops receiving messages for the heartbeat timeout, the
browser automatically starts legacy polling with `BACKGAMMON_POLL_INTERVAL_MS`.
Reconnect attempts continue with bounded backoff; once WebSocket traffic is
healthy again, fallback polling stops.

On HTTPS pages the frontend automatically upgrades the relative WebSocket path
to `wss://`. Nginx must proxy `/ws/` with HTTP/1.1 upgrade headers and preserve
the original `Host` and `X-Forwarded-Proto` headers so Django validates the same
public origin that served the page.

Realtime delivery depends on Redis through Django Channels in Docker and
production. Local Docker and production Compose start a `redis` service by
default, and the app reads `REDIS_URL` for the channel layer. Local non-Docker
runs can omit `REDIS_URL`; Django then uses an in-memory channel layer suitable
for a single development process. The project includes Daphne so
`manage.py runserver` serves the ASGI app and accepts WebSocket connections in
development.

## Make Commands

```bash
make help
```

Common commands:

```bash
make install         # install dependencies with uv
make env             # create .env from .env.template if it does not exist
make check           # run Django system checks
make test            # run Django tests for backgammon and games
make lint            # check formatting, Python lint and types, JS syntax and Django
make typecheck       # Django-aware mypy
make format          # format Python code with black
make migrate         # apply Django migrations locally
make run             # start Django dev server
make run-in-docker   # build and run app with Docker Compose
make test-in-docker  # run tests in Docker
make lint-in-docker  # run lint checks in Docker
```

See [Python type checking](docs/type-checking.md) for the mypy scope and known
limitations.

## Environment Variables

Runtime variables are defined in `.env.template`.

| Variable                           | Required               | Default                                 | Description                                                                 |
|------------------------------------|------------------------|-----------------------------------------|-----------------------------------------------------------------------------|
| `DOCKER_IMAGE`                     | Docker/prod            | `games:latest`                          | Image used by Compose. In production this is written to `.version` by CI.   |
| `APP_HOST`                         | No                     | `localhost`                             | Informational host value for local/server scripts.                          |
| `APP_PORT`                         | Yes for Docker/prod    | `8000`                                  | Port exposed by uvicorn and bound on `127.0.0.1`.                           |
| `APP_VERSION`                      | No                     | `develop`                               | Version shown in the navbar; production release writes it to `.version`.   |
| `DJANGO_DEBUG`                     | No                     | `false` in template, `true` without env | Enables Django debug mode. Keep `false` in production.                      |
| `DJANGO_SECRET_KEY`                | Yes for Docker/prod    | none                                    | Django secret key. Generate a strong unique value for production.           |
| `DJANGO_ALLOWED_HOSTS`             | Yes for Docker/prod    | `localhost,127.0.0.1`                   | Comma-separated Django allowed hosts.                                       |
| `DJANGO_CSRF_TRUSTED_ORIGINS`      | For HTTPS/domain forms | empty                                   | Comma-separated trusted origins, for example `https://games.example.com`.   |
| `DJANGO_USE_X_FORWARDED_HOST`      | No                     | `false`                                 | Whether Django should trust `X-Forwarded-Host`.                             |
| `DJANGO_SESSION_COOKIE_SECURE`     | No                     | `true` when debug is off                | Send the session cookie only over HTTPS.                                    |
| `DJANGO_CSRF_COOKIE_SECURE`        | No                     | `true` when debug is off                | Send the CSRF cookie only over HTTPS.                                       |
| `REDIS_URL`                        | Yes for WS/prod        | `redis://redis:6379/0` in Docker        | Redis URL used by Django Channels for WebSocket game state fan-out.         |
| `BACKGAMMON_DEBUG_TOOLS`           | No                     | follows `DJANGO_DEBUG`                  | Enables development helper buttons in the game UI.                          |
| `BACKGAMMON_DICE_MODE`             | No                     | `independent`                           | Dice generation mode: `independent` or `player_bag`.                        |
| `BACKGAMMON_DOUBLES_SELECTION_MODE` | No                     | `FIRST`                                 | Doubles-only selection: `FIRST`, `MIN`, or `MAX` from two independent dice.   |
| `BACKGAMMON_ANIMATIONS_ENABLED`    | No                     | `true`                                  | Enables checker movement animations in the board UI.                        |
| `BACKGAMMON_POLL_INTERVAL_MS`      | No                     | `1000`                                  | Browser polling interval for refreshing active game state, in milliseconds. |
| `BACKGAMMON_QUICK_NOTIFICATIONS_ENABLED` | No               | `true`                                  | Enables quick in-game notifications.                                        |
| `BACKGAMMON_NOTIFICATION_DISPLAY_MS` | No                   | `4500`                                  | Quick-notification display time in milliseconds; minimum `1000`.           |
| `BACKGAMMON_CHECKER_COUNT_PRESETS` | No                     | `10,13,15`                              | Comma-separated checker-count choices for the new-game setup dialog.        |
| `ALLOW_USER_REGISTRATION`          | No                     | `false`                                 | Enables the public signup page and account creation when set to `true`.     |
| `SQLITE_PATH`                      | Yes for Docker/prod    | `/app/.data/db.sqlite3` in template     | SQLite database path inside the container.                                  |

Local non-Docker runs can omit `.env`; settings default to `.data/db.sqlite3`
and an in-memory WebSocket channel layer.

Both secure-cookie variables default to `false` with `DJANGO_DEBUG=true` and
`true` with `DJANGO_DEBUG=false`. Keep them `true` for HTTPS deployments. For
local Docker over plain HTTP with the template's `DJANGO_DEBUG=false`, explicitly
set both to `false`; otherwise browsers will not send the cookies over HTTP.
Boolean settings accept `1`, `true`, `yes`, and `on` (case-insensitive) as true.
Compose sets `APP_SERVICE` internally to select app, test, or lint mode.

### Doubles-only selection

For games created with “Только дубликаты”, each roll generates two independent
fair dice, selects one value, and returns it on both dice with four available moves:

| Mode | Selection | Input (2, 5) | Input (5, 2) | Weights out of 36 for values 1 through 6 |
|------|-----------|--------------|--------------|-----------------------------------------|
| `FIRST` | First die | 2/2 | 5/5 | 6, 6, 6, 6, 6, 6 |
| `MIN` | Minimum | 2/2 | 2/2 | 11, 9, 7, 5, 3, 1 |
| `MAX` | Maximum | 5/5 | 5/5 | 1, 3, 5, 7, 9, 11 |

`FIRST` preserves uniform doubles. `MIN` favors smaller values; `MAX` favors larger
values. Equal input dice remain the same double in every mode.

An enabled valid `BACKGAMMON_DOUBLES_SELECTION_MODE` row in Django admin overrides
the environment setting. Missing, disabled, or invalid database values fall back
to the environment, and an invalid environment value falls back to `FIRST`.
The migration seeds a disabled `FIRST` row. Changes take effect on the next roll,
including in active games, without modifying already rolled dice or history.
The create-game dialog shows the effective selection mode when the page loads.
Doubles-only games bypass `player_bag`; regular games retain their configured
`BACKGAMMON_DICE_MODE` behavior.

Example production-ish `.env`:

```dotenv
DOCKER_IMAGE="games:latest"
APP_HOST=localhost
APP_PORT=8000

DJANGO_DEBUG=false
DJANGO_SECRET_KEY=replace-with-a-strong-secret
DJANGO_ALLOWED_HOSTS=games.example.com,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=https://games.example.com
DJANGO_USE_X_FORWARDED_HOST=false
DJANGO_SESSION_COOKIE_SECURE=true
DJANGO_CSRF_COOKIE_SECURE=true
REDIS_URL=redis://redis:6379/0
BACKGAMMON_DEBUG_TOOLS=false
BACKGAMMON_DICE_MODE=independent
BACKGAMMON_DOUBLES_SELECTION_MODE=FIRST
BACKGAMMON_ANIMATIONS_ENABLED=true
BACKGAMMON_POLL_INTERVAL_MS=1000
BACKGAMMON_QUICK_NOTIFICATIONS_ENABLED=true
BACKGAMMON_NOTIFICATION_DISPLAY_MS=4500
BACKGAMMON_CHECKER_COUNT_PRESETS=5,10,15
ALLOW_USER_REGISTRATION=false

SQLITE_PATH=/app/.data/db.sqlite3
```

## Runtime Game Settings

Backgammon-specific runtime settings can be managed in Django admin through the
`AppSetting` model. Environment variables are still the fallback: a database row
overrides the environment only when its `is_enabled` flag is checked. If the row
is missing, disabled, or contains an invalid value, the app uses the value from
the environment-backed Django setting.

The migration creates rows for the current backgammon settings with
`is_enabled=false`, so a deployment keeps its existing `.env` behavior until an
admin explicitly enables a row.

Available setting keys:

| Key                                | Value examples                                      | Effect                                                                             |
|------------------------------------|-----------------------------------------------------|------------------------------------------------------------------------------------|
| `BACKGAMMON_DEBUG_TOOLS`           | `true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off` | Shows or hides development helper buttons and endpoints.                           |
| `BACKGAMMON_DICE_MODE`             | `independent`, `player_bag`                         | Selects dice generation mode for player rolls.                                     |
| `BACKGAMMON_ANIMATIONS_ENABLED`    | `true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off` | Enables or disables checker movement animations.                                   |
| `BACKGAMMON_POLL_INTERVAL_MS`      | `250`, `750`, `1000`, `2000`                        | Browser polling interval in milliseconds; values below `250` are clamped to `250`. |
| `BACKGAMMON_CHECKER_COUNT_PRESETS` | `5,13,20`, `3,5,15`                                 | Checker-count choices from `1` to `20` in the setup dialog; `15` is always available. |

Dice modes:

- `independent`: each die is rolled independently with OS randomness. This is
  closest to physical dice and remains the default.
- `player_bag`: each player gets a per-game virtual bag of all 36 ordered dice
  pairs, from `[1,1]` through `[6,6]`. A pair is removed from that player's
  current cycle after it appears; after 36 personal rolls the bag starts again.
  The next pair is still selected with OS randomness from the remaining pairs,
  but long swings in double counts are smoothed.

For admin copy/paste, the `value` field help text also lists the allowed values
for every supported key.

## GitHub Actions

Workflows:

- `tests.yaml`: runs on PRs to `main` and pushes to `main`; builds Docker test image,
  runs Dockerized lint, then Dockerized tests.
- `release.yaml`: runs on semver tags like `0.1.0`; builds and pushes the service image
  to GHCR, creates a GitHub Release, copies deployment files to the server, and runs deploy.
- `scan.yaml`: scans the service image and filesystem with pinned Trivy, and
  runs secret/static scans on `main` and weekly. The filesystem scan checks
  dependency vulnerabilities and configuration; Opengrep checks source code.
  Trivy saves separate JSON reports and fails its jobs for findings at the
  configured severity levels.
- `codeql.yaml`: runs CodeQL Python analysis on `main` and weekly.

The image scan applies `.github/scan/trivy-ignore.rego` to three findings for
the `setuptools 70.3.0` component in the inspected Python base-image SBOM. The
pinned image's pip installation and bundled ensurepip wheel contain only the
vendored `pkg_resources` portion of setuptools, not the affected package-index,
sdist-builder, or Windows wheel-installation code. The exceptions are limited
to the inspected amd64 base layer; review its contents and update
the policy whenever the pinned image changes. The filesystem scan does not use
this policy. The advisories are [CVE-2025-47273](https://nvd.nist.gov/vuln/detail/CVE-2025-47273),
[CVE-2026-59890](https://nvd.nist.gov/vuln/detail/CVE-2026-59890), and
[GHSA-xmj3-9gf7-h52w](https://github.com/advisories/GHSA-xmj3-9gf7-h52w).

The Trivy filesystem scan includes development dependencies from `uv.lock` and
checks supported infrastructure configuration; it is not a general Python or
JavaScript source-code analyzer. Its report is `trivy-fs`; the image
report is `trivy-image`. A finding in either scan fails its job, including
LOW-severity findings. CI failures caused by scan or database download errors
must be investigated separately from vulnerability findings.

The Trivy jobs use separate GitHub-hosted runners, read-only repository
permissions, no persisted checkout credentials, a pinned binary SHA-256, and
full commit SHAs for checkout and artifact upload. Updating Trivy requires
reviewing both its version and archive hash. These controls do not prove a
release was safe before publication: Trivy's vulnerability database and
configuration checks are downloaded separately and the runner has network
access. Other jobs in the workflow have their own dependencies and are not
covered by these Trivy-specific controls.

### CI/CD Secrets

Release deployment needs these repository secrets:

| Secret              | Description                                       |
|---------------------|---------------------------------------------------|
| `SSH_PKEY`          | Private SSH key used by the deploy job.           |
| `SSH_PORT`          | SSH port on the target server.                    |
| `SSH_USER`          | SSH deploy user.                                  |
| `SSH_HOST`          | Target server host/IP.                            |
| `PROD_PROJECT_ROOT` | Project root on the server, usually `/opt/games`. |

GitHub's built-in `GITHUB_TOKEN` is used to push images to GHCR and create releases.

## Release

Create and push a semver tag:

```bash
git tag 0.1.0
git push origin 0.1.0
```

The release workflow publishes:

- `ghcr.io/<owner>/<repo>:0.1.0`
- `ghcr.io/<owner>/<repo>:latest`

Then it writes `.version` on the server and runs `bin/deploy`.

## Server

See `INSTALL.md` for full setup. In short, production uses:

- Docker Compose with only the app container.
- SQLite persisted in `/opt/games/.data/db.sqlite3`.
- `/opt/games/.data` must be writable by UID/GID `1010`.
- systemd service `games.service`.
- Nginx as reverse proxy to `127.0.0.1:${APP_PORT}`.
- `/health/` as an unauthenticated health endpoint.

Server helper examples:

```bash
cd /opt/games
bin/service status
bin/service logs --tail 100
bin/service restart
bin/service health
```

## Useful Direct Commands

```bash
uv run python src/manage.py check
uv run python src/manage.py test backgammon games
uv run black --check .
docker compose config
docker compose up --build app
docker compose up --build --exit-code-from test test
docker compose up --build --exit-code-from lint lint
```
