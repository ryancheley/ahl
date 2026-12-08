# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A scraper (`program.py`) that loads AHL data from the HockeyTech API
(lscluster.hockeytech.com) into `my_database.db` (SQLite, ~90 MB), served by
**Datasette 0.65.6** at ahl.ryancheley.com. There is no Django app; ignore
any old references to `games.db`, `manage.py`, or Django.

Deployed with Coolify (Traefik in front) on h-web-p-002 from the `Dockerfile`.
Pull requests get Coolify preview deployments (`docs/previews.md`); there is no UAT server.
The database is pushed separately with `just db-push` (the owner runs that,
never an agent).
On the host the db lives in `/data/ahl/` (owned by the container's `appuser`,
uid 1000), mounted at `/data` in the container by a Coolify *directory* mount.
Deleting that mount in Coolify can `rm -rf` the host folder: copy the db out first. The host's `/data` itself is
Coolify's data dir: never mount it or change its ownership. Prod is the only
current copy (Coolify's "Load today" task scrapes into it); `just db-pull`
before changing a local db you intend to push.

## Layout

- `program.py`: scraper CLI (click). `init_database()` creates tables, then calls
  `apply_views_and_indexes()` (`SCHEMA_SQL`: the `team_game_results` view + indexes)
- `metadata.yaml`: Datasette metadata and canned queries (single source of truth; there is no metadata.json)
- `plugins/`: Datasette plugins (every `.py` here is loaded)
  - `hardening.py`: per-connection SQLite size limits, quiet error tracebacks,
    rate limits in previews only (prod's are Traefik labels in the infra repo)
  - `team_seasons.py`: `/team`, `/team/<slug>[/<season_id>]`, `/compare?team=&a=&b=`
  - `playoff_predictor_plugin.py`: `/playoffs`, `/playoffs/data`, `/playoffs/dates`
  - `predictor.py`: `/predict`, `/predict/run`, `/predict/games`, `/predict/standings` (Monte Carlo, uses `monte_carlo.py`)
  - `templates/`: Jinja templates extending Datasette's `base.html`
- `playoff_predictor.py`, `retrain.py`, `hockeydb_scraper.py`: offline jobs that write prediction/franchise tables
- `smoke_test.py`: abuse/load smoke test (`just smoke` against `just up`)
- `serve.sh`: container entrypoint; with `AHL_PREVIEW` set (Coolify preview
  deployments) it serves a private db copy with the branch's schema. See `docs/previews.md`
- `docs/hardening.md`: audit, Datasette settings, Traefik labels, container limits

## Commands

- `just lint` (ruff + ty), `just test` (pytest), `uv run ruff format .`
- `just up` / `just down` / `just logs`: Docker Compose (mounts `./my_database.db`)
- `just datasette`: serve locally without Docker
- `just today`, `just season <id>`, `just list-seasons`: scrape
- `just schema [db=...]`: apply the view + indexes to an existing db (idempotent)
- `just smoke`: hostile/concurrent requests against a running instance

CI (`.github/workflows/ci.yml`) runs ruff, ty, and pytest on Python 3.15.
The type checker is **ty**.

## Conventions

- **Team results:** always use the `team_game_results` view (regular-season
  finals only, one row per team per game; `result` in W/L/OTL/SOL/T, `points`,
  `gf`, `ga`, `is_home`, `game_number`). Don't re-derive W/L from
  `gamedata.game_status`. Unplayed games carry a time string as status, and
  `LIKE 'Final%'` also matches OT/SO losses.
- **Schema changes** (tables, views, indexes) go in `program.py` (`init_database` /
  `SCHEMA_SQL`) so they survive a rebuild, plus a command the owner runs. Never
  edit `my_database.db` directly; test against a copy or the pytest fixture db.
- **Seasons:** look up IDs in `season` (`career=1, playoff=0` = regular season).
  90 = 2025-26, 94 = 2026-27. "Current" = latest regular season whose start_date has passed.
- **Teams:** `team.name` is the current name only. Relocations get a new
  `team_id`; link them via `franchise_history` (era rows with start/end year).
  One team_id (390, Utica) appears in two franchises.
- **Plugin routes** must: query through `datasette.get_database().execute()`
  (inherits `sql_time_limit_ms` and the thread pool; `execute_fn` does **not**
  apply the time limit), validate and bound every param, send `Cache-Control`,
  and keep CPU-heavy work off the event loop (`asyncio.to_thread` + lock) or cached.
- Commit messages start with an emoji and are ≤65 chars after it (prek hook).
  Work on a feature branch; never push to main.
