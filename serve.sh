#!/bin/sh
# Start Datasette on /data/my_database.db. In a Coolify preview deployment
# (AHL_PREVIEW set as a *preview* environment variable), serve a private copy
# with this branch's schema applied, so a preview never writes production data.
set -e
DB=/data/my_database.db
if [ -n "$AHL_PREVIEW" ]; then
    if [ ! -f "$DB" ]; then
        echo "AHL_PREVIEW: $DB is not mounted in this preview" >&2
        exit 1
    fi
    cp "$DB" /tmp/my_database.db
    python /app/program.py schema --db /tmp/my_database.db
    DB=/tmp/my_database.db
fi
exec datasette serve "$DB" "$@"
