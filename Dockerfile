FROM python:3.15-slim

# Set timezone
ENV TZ=America/Los_Angeles

# Write logs to an image-owned directory rather than the root-owned /data volume,
# which the non-root appuser cannot write to at runtime.
ENV AHL_LOG_DIR=/app/logs

# curl is only for the HEALTHCHECK; datasette comes from the locked deps below
RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

WORKDIR /app

# Copy project files
COPY pyproject.toml uv.lock ./
COPY program.py monte_carlo.py retrain.py playoff_predictor.py playoff_simulations.py ./
COPY plugins ./plugins
COPY metadata.yaml serve.sh ./

# Install exactly what uv.lock pins (hash-checked), same as CI tests
RUN uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt && \
    uv pip install --python /usr/local/bin/python --no-cache-dir -r /tmp/requirements.txt

# Create data directory for persistent database storage
WORKDIR /data

# Create non-root user and give it ownership of app and data directories
RUN adduser --disabled-password --gecos "" appuser && \
    mkdir -p /app/logs && \
    chown -R appuser:appuser /app /data

USER appuser

# Expose port for datasette
EXPOSE 8001

# Health check
# /-/versions.json runs no SQL, so it reports process health even while the
# SQL thread pool is saturated (the index page counts every table).
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -fsS -o /dev/null http://localhost:8001/-/versions.json || exit 1

# Start datasette with database from persistent volume.
# Hardening (verified against `datasette --help-settings` for 0.65.5 and the
# 0.65.5 docs/settings.rst):
#   num_sql_threads=2         at most 2 queries run at once; the rest queue
#   sql_time_limit_ms=500     legit queries are <60ms; caps a bad query at 0.5s
#                             (?_timelimit= can only lower it, never raise it)
#   max_returned_rows=1000    rows per query; also caps ?_size=
#   default_page_size=50      table pages fetch 51 rows instead of 101
#   facet_*_time_limit_ms     facets are off; belt and braces if re-enabled
#   default_cache_ttl=3600    data changes daily; proxy/CDN can serve repeats
#   allow_csv_stream/download off  no full-table CSV or 90 MB db downloads
#   max_csv_mb=5              caps the non-streamed CSV export too
# plugins/hardening.py also caps SQLite string/blob size (randomblob bombs).
# serve.sh picks the db (a private copy in Coolify previews) and runs
# `datasette serve <db>` with these options.
ENTRYPOINT ["/app/serve.sh"]
CMD ["--metadata", "/app/metadata.yaml", \
     "--host", "0.0.0.0", \
     "--port", "8001", \
     "--plugins-dir", "/app/plugins", \
     "--template-dir", "/app/plugins/templates", \
     "--setting", "suggest_facets", "off", \
     "--setting", "allow_facet", "off", \
     "--setting", "allow_csv_stream", "off", \
     "--setting", "allow_download", "off", \
     "--setting", "num_sql_threads", "2", \
     "--setting", "sql_time_limit_ms", "500", \
     "--setting", "max_returned_rows", "1000", \
     "--setting", "default_page_size", "50", \
     "--setting", "facet_time_limit_ms", "100", \
     "--setting", "facet_suggest_time_limit_ms", "20", \
     "--setting", "default_cache_ttl", "3600", \
     "--setting", "max_csv_mb", "5"]
