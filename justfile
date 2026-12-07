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
    echo "Stopping datasette via Coolify API..."
    curl -sf -X POST "$COOLIFY_HOST/api/v1/applications/$COOLIFY_APP_UUID/stop" \
        -H "Authorization: Bearer $COOLIFY_TOKEN"
    echo "Copying database..."
    scp my_database.db {{PROD_HOST}}:/data/my_database.db
    echo "Cleaning up WAL/SHM files..."
    ssh {{PROD_HOST}} 'rm -f /data/my_database.db-wal /data/my_database.db-shm'
    echo "Starting datasette via Coolify API..."
    curl -sf -X POST "$COOLIFY_HOST/api/v1/applications/$COOLIFY_APP_UUID/start" \
        -H "Authorization: Bearer $COOLIFY_TOKEN"
    echo "Done."

UAT_HOST := "root@h-web-t-002"

@db-push-uat:
    #!/usr/bin/env bash
    set -euo pipefail
    source .env
    echo "Stopping datasette via Coolify API..."
    curl -sf -X POST "$COOLIFY_HOST/api/v1/applications/$COOLIFY_UAT_APP_UUID/stop" \
        -H "Authorization: Bearer $COOLIFY_TOKEN"
    echo "Copying database..."
    scp my_database.db {{UAT_HOST}}:/data/my_database.db
    echo "Cleaning up WAL/SHM files..."
    ssh {{UAT_HOST}} 'rm -f /data/my_database.db-wal /data/my_database.db-shm'
    echo "Starting datasette via Coolify API..."
    curl -sf -X POST "$COOLIFY_HOST/api/v1/applications/$COOLIFY_UAT_APP_UUID/start" \
        -H "Authorization: Bearer $COOLIFY_TOKEN"
    echo "Done."

@db-pull:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "Backing up current database..."
    cp my_database.db my_database.db.orig 2>/dev/null || true
    echo "Pulling production database (including WAL/SHM files)..."
    scp root@h-web-p-002:/data/my_database.db my_database.db
    scp root@h-web-p-002:/data/my_database.db-wal my_database.db-wal 2>/dev/null || true
    scp root@h-web-p-002:/data/my_database.db-shm my_database.db-shm 2>/dev/null || true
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
