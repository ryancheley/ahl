# AHL Scraper

A Python web scraping application that collects comprehensive game data from the American Hockey League (AHL) and serves it through an interactive datasette interface.

## Features

- **42 Seasons of Historical Data** — Complete game records from Season 49 through Season 91 (12,799+ games)
- **Current Season Coverage** — Season 90 (2025-26) with 798 played games, including scores, attendance, goals, and penalties
- **Player Database** — 9,013+ players with biographical information
- **Game Rosters** — Complete roster data linking players to games (21,060+ entries)
- **Automated Updates** — Daily scheduled scraping to keep data current
- **Interactive Analytics** — Powered by [datasette](https://datasette.io/) for SQL-based data exploration

## Helpful Links

- [Team season record](https://ahl-data.ryancheley.com/team/coachella-valley-firebirds): W-L-OTL-SOL, points %, home/away, last 10, streak for any regular season
- [Compare seasons](https://ahl-data.ryancheley.com/compare?team=coachella-valley-firebirds): this season vs last at the same number of games played, with a points-by-game chart
- [Year over Year Performance](https://ahl-data.ryancheley.com/my_database/yoy_performance?team=Coachella+Valley+Firebirds) (canned query)
- [Team Performance By Game](https://ahl-data.ryancheley.com/my_database/team_performance_by_day?team=Coachella+Valley+Firebirds&season_id=94) (canned query)
- [Browse all games](https://ahl-data.ryancheley.com/my_database/gamedata)
- [Playoff bracket](https://ahl-data.ryancheley.com/playoffs)

Team results come from the `team_game_results` view: one row per team per
regular-season final, with `result` (W/L/OTL/SOL), `points`, `gf`/`ga`,
`is_home`, and `game_number`. Use it instead of re-deriving results from
`gamedata.game_status`.

## Playoff Predictions

The application includes Monte Carlo-based playoff bracket predictions that update daily as the regular season progresses.

### Features

- **Projected Brackets** — Generate playoff predictions based on current standings for seasons before playoffs begin
- **Daily Updates** — Update predictions as teams' records change throughout the season
- **Win Probabilities** — Monte Carlo simulations show likelihood of each series outcome
- **Interactive Visualization** — View brackets and predictions in the `/playoffs` datasette page

### Quick Start

**For ongoing season predictions:**

```bash
# Generate or update projected playoffs for Season 90 (2025-26)
uv run playoff_predictor.py update --season-id 90 --projected
```

**Once the playoff season is officially created:**

```bash
# Update with actual playoff results
uv run playoff_predictor.py update --season-id 90
```

### Configuration

The system uses environment variables to map regular seasons to playoff seasons. Create a `.env` file in the project root:

```bash
# .env
AHL_SEASON_PAIRS={"77": 80, "81": 84, "86": 88, "90": 92}
```

**Default mapping** (if no `.env` file):
- Season 77 → Playoff 80 (2022-23)
- Season 81 → Playoff 84 (2023-24)
- Season 86 → Playoff 88 (2024-25)
- Season 90 → Playoff 92 (2025-26, once created)

Use `null` for seasons where the playoff season hasn't been created yet:

```bash
AHL_SEASON_PAIRS={"77": 80, "81": 84, "86": 88, "90": null}
```

### Deployment

**Environment Variables:**
- Set `AHL_SEASON_PAIRS` as an environment variable on your deployment platform
- Coolify: Add in dashboard → **Variables**
- Docker Compose: Set in `environment:` section
- GitHub Actions: Use repository secrets

**Daily Cronjob:**

```bash
# Add to your cronjob or CI/CD scheduler
0 2 * * * cd /path/to/ahl && AHL_SEASON_PAIRS='{"77": 80, "81": 84, "86": 88, "90": 92}' uv run playoff_predictor.py update --season-id 90 --projected
```

### Commands

- `playoff_predictor.py init` — Create playoff prediction tables
- `playoff_predictor.py update [--season-id N] [--projected] [--n-simulations 1000]` — Generate/update predictions
- `playoff_predictor.py status [--season-id N]` — Show last update time and prediction counts

## Getting Started

### Prerequisites
- Python 3.15+
- Just (recommended for command running)
- Docker (optional, for containerized deployment)

### Development Setup

1. **Clone the repository**
   ```bash
   git clone https://github.com/ryancheley/ahl.git
   cd ahl
   ```

2. **Install dependencies**
   ```bash
   uv sync              # Install dependencies from pyproject.toml
   ```

3. **Run the scraper**
   ```bash
   just load            # Execute the main scraping script
   ```

### Common Commands

**Scraping & Data**
- `just today`: load today's games
- `just season 94`: load a full season (94 = 2026-27)
- `just schema`: create/refresh the `team_game_results` view and indexes (idempotent; also run by every scraper command)

**Datasette**
- `just datasette`: serve locally without Docker
- `just up` / `just down` / `just logs`: Docker Compose
- `just smoke`: abuse/load smoke test against a running `just up`

**Quality**
- `just lint`: ruff + ty
- `just test`: pytest

See [docs/hardening.md](docs/hardening.md) for the deployment hardening notes (Traefik, container limits, settings).

## Architecture

The project uses SQLite for data storage:

- **my_database.db** — SQLite database with all scraped game data (games, goals, penalties, officials, players, game rosters, teams, arenas, conferences, divisions, seasons, dates)

### Data Flow

1. `program.py` scrapes the AHL website (lscluster.hockeytech.com)
2. Updates `my_database.db` with raw game data
3. Datasette provides interactive SQL interface at ahl-data.ryancheley.com

## Code Quality

- **Formatter**: ruff
- **Type Checker**: ty
- **Testing**: pytest-based test suite
- **Pre-commit Hooks**: prek validates commit messages (emoji prefix), formatting, and requirements compilation
