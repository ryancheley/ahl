# Development Tasks

@lint:
    uv run ruff check . --fix
    uv run ty check

@test:
    uv run pytest

# Create/refresh the team_game_results view and indexes (idempotent)
@schema db="my_database.db":
    uv run program.py schema --db {{db}}

# Abuse/load smoke test against a running `just up`
@smoke *ARGS:
    uv run smoke_test.py {{ ARGS }}

# Scraper CLI Commands

@today:
    uv run program.py today

@season season_id="90":
    uv run program.py season --season-id {{season_id}}

@game game_id:
    uv run program.py game {{game_id}}

@list-seasons:
    uv run program.py list-seasons

@init:
    uv run program.py init

# Docker Compose Tasks

@up *ARGS:
    docker compose up {{ ARGS }}

@down:
    docker compose down

@logs:
    docker compose logs -f

@shell:
    docker compose exec datasette /bin/bash

@rebuild *ARGS:
    docker compose up --build {{ ARGS }}

# Cleanup

@clean:
    rm -rf .pytest_cache __pycache__ *.pyc logs/*.log
    find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

# Database sync

PROD_HOST := "root@h-web-p-002"

@db-push:
    #!/usr/bin/env bash
    set -euo pipefail
    source .env
    # Prod is the live copy ("Load today" scrapes into it), so refuse to replace
    # it with a db that has fewer final games. FORCE=1 skips this (prod down,
    # or a deliberate rollback).
    if [ -z "${FORCE:-}" ]; then
        finals="select count(*) from gamedata where game_status like 'Final%'"
        prod=$(curl -sfG "https://ahl.ryancheley.com/my_database.json" --data-urlencode "sql=$finals" \
            -d _shape=arrayfirst -d _ttl=0 | tr -d '[] ') \
            || { echo "Can't read prod's game count; FORCE=1 just db-push to push anyway." >&2; exit 1; }
        local=$(uv run python -c "import sqlite3; print(sqlite3.connect('my_database.db').execute(\"$finals\").fetchone()[0])")
        if [ "$local" -lt "$prod" ]; then
            echo "Local db has $local final games, prod has $prod. Run just db-pull first, or FORCE=1 to overwrite." >&2
            exit 1
        fi
        echo "Local db has $local final games (prod: $prod)."
    fi
    echo "Stopping datasette via Coolify API..."
    curl -sf -X POST "$COOLIFY_HOST/api/v1/applications/$COOLIFY_APP_UUID/stop" \
        -H "Authorization: Bearer $COOLIFY_TOKEN"
    # Host /data/ahl is mounted at /data and owned by the container's appuser
    # (uid 1000). DELETE mode keeps reads working even if that ownership is
    # lost: a WAL db can't be opened without creating -shm. retrain.py sets WAL.
    echo "Switching database out of WAL mode..."
    uv run python -c "import sqlite3; c = sqlite3.connect('my_database.db'); print(c.execute('PRAGMA journal_mode = DELETE').fetchone()[0])"
    echo "Copying database..."
    scp my_database.db {{PROD_HOST}}:/data/ahl/my_database.db
    echo "Cleaning up WAL/SHM files and fixing ownership..."
    ssh {{PROD_HOST}} 'rm -f /data/ahl/my_database.db-wal /data/ahl/my_database.db-shm && chown 1000:1000 /data/ahl/my_database.db'
    echo "Starting datasette via Coolify API..."
    curl -sf -X POST "$COOLIFY_HOST/api/v1/applications/$COOLIFY_APP_UUID/start" \
        -H "Authorization: Bearer $COOLIFY_TOKEN"
    echo "Done."

@db-pull:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "Backing up current database..."
    cp my_database.db my_database.db.orig 2>/dev/null || true
    echo "Pulling production database (including WAL/SHM files)..."
    scp {{PROD_HOST}}:/data/ahl/my_database.db my_database.db
    scp {{PROD_HOST}}:/data/ahl/my_database.db-wal my_database.db-wal 2>/dev/null || true
    scp {{PROD_HOST}}:/data/ahl/my_database.db-shm my_database.db-shm 2>/dev/null || true
    echo "Done. Database pulled with all WAL/SHM data included."

# Local Datasette (without Docker)

@datasette:
    uv run datasette serve my_database.db \
        --metadata metadata.yaml \
        --plugins-dir plugins \
        --template-dir plugins/templates \
        --host 127.0.0.1 --port 8001

# Monte Carlo Game Predictor

@mc-init:
    uv run retrain.py init

@mc-train season_id="90":
    uv run retrain.py train --season-id {{season_id}}

@mc-status:
    uv run retrain.py status

@divisions season_id="90":
    uv run program.py divisions --season-id {{season_id}}
