"""Per-connection SQLite limits for the public, anonymous Datasette instance.

sql_time_limit_ms can't stop a single expensive opcode: randomblob(1e9) or
zeroblob(1e9) allocates 1 GB in one VM step before the progress handler runs.
Capping string/blob length makes those fail instantly. The largest real cell
in my_database.db is ~5.5 KB (playoff_prediction_snapshots JSON).
"""

import os
import sqlite3
import time
from urllib.parse import parse_qs

import datasette.handle_exception
from datasette import hookimpl

# Datasette prints a ~60-line rich traceback (with locals: SQL + params) for
# every handled error, including each 400 "query took too long". Under abuse
# that is a log-volume amplifier. Real 500s still get traceback.print_exc().
# ponytail: module attribute patch; drop if Datasette makes this configurable.
datasette.handle_exception.rich = None

MAX_VALUE_BYTES = 100_000  # max string/blob/row size; also bounds 1000-row responses
MAX_SQL_BYTES = 20_000  # max SQL text length


@hookimpl
def prepare_connection(conn):
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQL_BYTES)


# Rate limits for Coolify preview deployments. Prod gets the same numbers from
# Traefik labels (ryancheley/infra, docs/hardening.md), but Coolify strips
# traefik.* custom labels from previews, so a preview enforces them itself.
RATE = (10, 40)  # requests/s and burst, per client IP
SQL_RATE = (1, 5)  # requests with ?sql= or ?_where=, a separate bucket
INFLIGHT_IP = 4
INFLIGHT_ALL = 24


def take(buckets: dict, key, rate: float, burst: int, now: float) -> bool:
    """Token bucket: spend one token for key; False when none is left."""
    tokens, last = buckets.get(key, (burst, now))
    tokens = min(burst, tokens + (now - last) * rate)
    ok = tokens >= 1
    buckets[key] = (tokens - ok, now)
    return ok


async def _too_many(send):
    headers = [(b"content-type", b"text/plain"), (b"retry-after", b"1")]
    await send({"type": "http.response.start", "status": 429, "headers": headers})
    await send({"type": "http.response.body", "body": b"Too Many Requests"})


class PreviewLimiter:
    def __init__(self, app):
        self.app = app
        self.buckets: dict = {}
        self.inflight: dict[str, int] = {}
        self.total = 0

    async def __call__(self, scope, receive, send):
        xff = dict(scope.get("headers", [])).get(b"x-forwarded-for")
        if scope["type"] != "http" or xff is None:
            # No proxy header: a request straight to the container, i.e.
            # Coolify's health check, which must never be refused.
            return await self.app(scope, receive, send)
        ip = xff.decode().split(",")[-1].strip()  # the hop Traefik appended
        query = parse_qs(scope["query_string"].decode())
        sql = bool(query.get("sql") or query.get("_where"))
        rate, burst = SQL_RATE if sql else RATE
        if len(self.buckets) > 10_000:
            # ponytail: crude bound on idle IPs; fine for a preview's traffic.
            self.buckets.clear()
        if (
            self.total >= INFLIGHT_ALL
            or self.inflight.get(ip, 0) >= INFLIGHT_IP
            or not take(self.buckets, (ip, sql), rate, burst, time.monotonic())
        ):
            return await _too_many(send)
        self.total += 1
        self.inflight[ip] = self.inflight.get(ip, 0) + 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.total -= 1
            self.inflight[ip] -= 1
            if not self.inflight[ip]:
                del self.inflight[ip]


@hookimpl
def asgi_wrapper(datasette):
    if os.environ.get("AHL_PREVIEW"):  # serve.sh sets it in Coolify previews
        return PreviewLimiter
