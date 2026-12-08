#!/bin/sh
# Start Datasette on /data/my_database.db. In a Coolify preview deployment
# (Coolify sets COOLIFY_BRANCH=pull/<id>/head; AHL_PREVIEW forces it locally),
# serve a private copy with this branch's schema applied, so a preview never
# writes production data.
set -e
DB=/data/my_database.db
case "$COOLIFY_BRANCH" in pull/*) export AHL_PREVIEW=1 ;; esac  # predictor.py checks it too
if [ -n "$AHL_PREVIEW" ]; then
    if [ ! -f "$DB" ]; then
        echo "preview: $DB missing. Turn off 'preview suffix' on the /data/ahl storage in Coolify (docs/previews.md)" >&2
        exit 1
    fi
    cp "$DB" /tmp/my_database.db
    python /app/program.py schema --db /tmp/my_database.db
    DB=/tmp/my_database.db
fi
exec datasette serve "$DB" "$@"
