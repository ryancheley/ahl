# Hardening ahl.ryancheley.com

The site is public and anonymous, and it shares h-web-p-002 with other services.
The goal: under hostile or heavy traffic this site slows down or returns 429/400s,
and the host stays fine.

Layers, outermost first:

1. **Cloudflare** (proxied since 2026-12-24): per-IP rate limit on `/my_database` at the edge, TLS, and caching once a Cache Rule is added (pages send `Cache-Control: public, max-age=3600`).
2. **Traefik**: per-client rate limit (keyed on `CF-Connecting-IP`), per-IP and global in-flight caps, stricter limit for ad-hoc SQL. Previews get the same limits from `plugins/hardening.py` instead (`docs/previews.md`).
3. **Container limits**: a runaway can use at most 1.5 CPUs and 768 MB.
4. **Datasette settings**: 2 SQL threads, 500 ms per query, 1000 rows max.
5. **Plugins**: SQLite size caps, Monte Carlo work cached and off the event loop, bounded params.

Run `just up` then `just smoke` to check layers 3–5 locally.

## Audit findings (2026-12-07), ranked by risk

| # | Risk | Finding | Status |
|---|------|---------|--------|
| 1 | Critical | `/predict/standings` ran ~1000 Monte Carlo sims **per remaining game** (hundreds mid-season), synchronously on the event loop, on every anonymous GET. One client could freeze the site. | Fixed: computed once per season per day, under a lock, in a thread |
| 2 | High | Ad-hoc SQL can allocate 1 GB in one opcode (`randomblob(1e9)`, `zeroblob`). `sql_time_limit_ms` doesn't stop it (measured 1.4 s / 1 GB). With no container memory limit, that risks the host. | Fixed: `plugins/hardening.py` caps strings/blobs at 100 KB (largest real cell is 5.5 KB) |
| 3 | High | No container CPU/memory limits | Set them in Coolify (below) |
| 4 | High | No rate limiting or concurrency caps at the proxy | Fixed: Traefik labels in the infra repo (below) |
| 5 | Med-High | Ad-hoc SQL (cross joins, recursive CTEs, huge sorts) ran for the full 1 s default on both SQL threads | `sql_time_limit_ms=500` (legit queries take <60 ms), stricter Traefik limit for `?sql=`/`?_where=` |
| 6 | Medium | `/predict/run`: `n_simulations` up to 100k ran synchronously on the event loop; every anonymous GET **wrote** to `mc_predictions`, which nothing reads; reflected XSS in the error message (`Invalid parameters: <input>`) | Fixed: param whitelist/clamp, thread + lock, write removed, no input echo |
| 7 | Medium | Playoff plugin opened its own `sqlite3` connections in async handlers (blocking the event loop, no time limit), took `?date=` unvalidated, returned raw exception text, and ran N+1 team-name queries | Fixed: `db.execute()` (time-limited, thread pool), ISO-date validation, one name query |
| 8 | Medium | `gamedata` had **no indexes**, so every team/season query was a full scan | `just schema` adds them (team+season, season, date, plus `game_id` on goals/penalties/goalies) |
| 9 | Medium | Every handled error (even each 400 "too long") printed a ~60-line rich traceback with locals (SQL + params), about 250 ms of event-loop time per error, and Docker's json-file logs don't rotate by default | Fixed in `plugins/hardening.py`; also check log rotation on the host |
| 10 | Low-Med | `default_cache_ttl` was 5 s, and plugin routes sent no `Cache-Control`, so nothing upstream could cache | 3600 s everywhere; 300 s for 404s |
| 11 | Low | Supply chain: Dockerfile curled `metadata.yaml` from GitHub `main` at build time (unreviewed and unpinned); deps were re-resolved at build time, ignoring `uv.lock`; `pip install datasette` was unpinned | `COPY metadata.yaml`; `uv export --frozen` (hash-checked); removed stray pip install |
| 12 | Low | `metadata.json` had drifted from `metadata.yaml` (different W/L logic); `entrypoint.sh` was leftover Django | Deleted both; `metadata.yaml` is the source of truth |
| 13 | Low | Healthcheck hit `/`, which counts every table (SQL threads), so it could flap under load | Uses `/-/versions.json` (no SQL) |
| 14 | Low | Startup hook runs `uv run retrain.py train` (blocks first request up to 60 s, may need network, writes the db) | **Not changed**: it may be how prod refreshes `mc_team_stats`; move it to the daily job |
| 15 | Correctness | Standings sim gives 1 point for **any** simulated loss (`np.where(away_any_win, 1, 0)`), including regulation; its current-standings SQL has its own W/L rules | **Not changed**: out of scope, flagged |

Already fine: `_timelimit` can only *lower* the limit; `_size` is capped at
`max_returned_rows`; facets, CSV streaming, and db download were already off;
requests with cookies get `private, no-store` from Datasette, so a CDN never
caches personalized pages.

## Ad-hoc SQL: keep it, with limits

**Recommendation: keep `default_allow_sql` on.** Ad-hoc SQL is the point of a
Datasette site. With 2 threads × 500 ms, the 100 KB value cap, container limits,
and the Traefik SQL router, the worst a hostile client can do is make *this* site
slow, never the host. If abuse shows up anyway, add
`"--setting", "default_allow_sql", "off"` to the Dockerfile CMD.

Verified with `default_allow_sql off`:

- **Breaks (403):** `?sql=` (the SQL editor and README-style links) and `?_where=` filters.
- **Keeps working:** table browsing, column filters (`?home_team_id=445`), canned queries, `/team`, `/compare`, `/playoffs`, `/predict*`.

The old README `?sql=` links were already broken: they pointed at a `games`
database/table that doesn't exist. They now point at the canned queries and pages.

## Datasette settings (Dockerfile CMD)

Verified against `datasette --help-settings` and `docs/settings.rst` for 0.65.5 and 0.65.6 (the docs are identical).

| Setting | Value | Why |
|---|---|---|
| `num_sql_threads` | 2 | at most 2 queries at once; the rest queue |
| `sql_time_limit_ms` | 500 | legit queries measured <60 ms; `?_timelimit=` can only lower it |
| `max_returned_rows` | 1000 | also caps `?_size=`; × 100 KB cap bounds a response |
| `default_page_size` | 50 | table pages fetch 51 rows instead of 101 |
| `facet_time_limit_ms` / `facet_suggest_time_limit_ms` | 100 / 20 | facets are off; belt and braces |
| `default_cache_ttl` | 3600 | data changes daily |
| `allow_csv_stream`, `allow_download`, `allow_facet`, `suggest_facets` | off | already set |
| `max_csv_mb` | 5 | caps the non-streamed CSV export too |

## Traefik labels (infra repo)

The labels live in **ryancheley/infra**, `coolify/applications.tf`, as
`custom_labels` on `coolify_application.ahl_data`. Change them there and
`just apply coolify`, not in Coolify's UI: the next apply would overwrite a UI
edit. They take effect on the app's next deploy.

`custom_labels` is the container's **whole** label set: Coolify's generated
Traefik and Caddy labels plus the ones below. Once it is set, Coolify stops
regenerating labels, so a domain or port change has to be made in that file too.

The HTTPS router's chain is:

```
ahl-inflight-all,ahl-inflight-ip,ahl-ratelimit,gzip
```

The site is public (an IP allowlist, `ahl-allow`, was removed in
ryancheley/infra#73 once these limits were in place). The limits:

```
traefik.http.middlewares.ahl-ratelimit.ratelimit.average=10
traefik.http.middlewares.ahl-ratelimit.ratelimit.period=1s
traefik.http.middlewares.ahl-ratelimit.ratelimit.burst=40
traefik.http.middlewares.ahl-ratelimit.ratelimit.sourcecriterion.requestheadername=CF-Connecting-IP
traefik.http.middlewares.ahl-inflight-ip.inflightreq.amount=4
traefik.http.middlewares.ahl-inflight-ip.inflightreq.sourcecriterion.requestheadername=CF-Connecting-IP
traefik.http.middlewares.ahl-inflight-all.inflightreq.amount=24
traefik.http.middlewares.ahl-inflight-all.inflightreq.sourcecriterion.requesthost=true
```

- **`ratelimit` 10/s, burst 40, per client IP** (see [Cloudflare](#cloudflare) for how the client is identified). A page view is the HTML plus a few
  static assets (the playoffs page adds two JSON fetches), so a person opening
  several tabs stays well inside the burst. Sustained scripted traffic above 10/s gets 429s.
- **`inflight-ip` 4.** One IP can't hold more than 4 requests open. Hostile SQL
  costs ≤0.5 s each, so a single client can't build a deep queue.
- **`inflight-all` 24** (keyed by host, so it is global for the site). Past 24
  concurrent requests, Traefik returns 429 immediately instead of queueing behind
  the 2 SQL threads. Overload becomes fast refusals, not slow timeouts.

Measured with `just smoke --base https://ahl.ryancheley.com` (2026-12-07): 40
concurrent requests from one IP went from 35×200 / 5×400 (slowest 2.1 s, worst
health probe 1.19 s) to 8×200 / 1×400 / 31×429 (slowest 0.8 s, health 0.06 s).
After opening the site and adding the SQL router: 12 back-to-back `?sql=`
requests gave 7×200 then 429s, while `/-/versions.json` stayed 12×200.

**Stricter limit for ad-hoc SQL (applied).** A higher-priority router gives
`?sql=` / `?_where=` requests 1 req/s per IP, burst 5, plus the in-flight caps.
It uses Traefik **v3** `QueryRegexp` (the proxy is `traefik:v3.8`). If an IP
allowlist is ever added back, it must go on this router too, or SQL requests
bypass it.

```
traefik.http.middlewares.ahl-ratelimit-sql.ratelimit.average=1
traefik.http.middlewares.ahl-ratelimit-sql.ratelimit.period=1s
traefik.http.middlewares.ahl-ratelimit-sql.ratelimit.burst=5
traefik.http.middlewares.ahl-ratelimit-sql.ratelimit.sourcecriterion.requestheadername=CF-Connecting-IP
traefik.http.routers.ahl-sql.rule=Host(`ahl.ryancheley.com`) && (QueryRegexp(`sql`, `.+`) || QueryRegexp(`_where`, `.+`))
traefik.http.routers.ahl-sql.priority=1000
traefik.http.routers.ahl-sql.entryPoints=https
traefik.http.routers.ahl-sql.tls=true
traefik.http.routers.ahl-sql.tls.certresolver=letsencrypt
traefik.http.routers.ahl-sql.service=https-0-mssws0kogo8og4go044ogswo
traefik.http.routers.ahl-sql.middlewares=ahl-inflight-all,ahl-inflight-ip,ahl-ratelimit-sql,gzip
```

The entrypoint, cert resolver and service name match the existing HTTPS router
in the infra file.

### Cloudflare

`ahl.ryancheley.com` is proxied through Cloudflare (orange cloud) since
2026-12-24 (ryancheley/infra#106). The zone lives in the infra repo's
`cloudflare/` module: records in `dns.tf`, rules in `rulesets.tf`, SSL mode
Full (strict). Change it there and `just apply cloudflare`, not in the dashboard.

**Client identification.** Behind the proxy Traefik sees Cloudflare edge IPs, so
without help every visitor on the same edge node shares one bucket (after the
proxy went live, 60 parallel requests got `max connections reached: 4` from
Traefik before Cloudflare's own limit fired). `ahl-ratelimit`, `ahl-ratelimit-sql`
and `ahl-inflight-ip` therefore key on `CF-Connecting-IP` (ryancheley/infra#107).
`ahl-inflight-all` stays keyed by host.

The origin firewall still accepts 80/443 from anywhere, so a client that connects
to the server IP directly can forge `CF-Connecting-IP` and dodge the per-client
limits. Requests without the header share one bucket, and `ahl-inflight-all`
caps the whole site regardless. Closing this means limiting 80/443 to Cloudflare's
ranges, which would break the DNS-only hosts on h-web-p-002 (including the
`*.ahl` preview wildcard), so it hasn't been done.

**Edge rate limit.** The Free plan's one rate-limiting rule blocks an IP for 10 s
after 50 requests in 10 s on paths starting `/my_database` (table pages and
`?sql=`). Free rules can only match the path (no host or query string), so it
can't single out `sql=`. No other host in the zone serves that path. A blocked
client gets Cloudflare's `error code: 1015` page with status 429.

**Previews stay DNS-only.** `*.ahl.ryancheley.com` is two levels deep, beyond the
free Universal SSL certificate, so proxying it would break HTTPS. Previews keep
their in-app limits (`plugins/hardening.py`).

**Not done yet: caching.** The data changes once a day and pages send
`public, max-age=3600`, but Cloudflare doesn't cache HTML by default. A Cache Rule
marking `ahl.ryancheley.com/*` "Eligible for cache" would keep repeat hits off the
server.

## Container limits (Coolify → Resource Limits)

| Field | Value |
|---|---|
| Number of CPUs | `1.5` |
| Maximum Memory Limit | `768m` |
| Maximum Swap Limit | `768m` (same as memory = no swap) |
| Swappiness | `0` |

Measured under `just smoke` at 60 concurrent hostile+normal requests: about 80–110 MB
RSS. 768 MB leaves room for two worst-case 1000-row × 100 KB responses in
flight. 1.5 CPUs covers the 2 SQL threads plus the event loop and leaves the rest
of the host to its other tenants. `docker-compose.yml` uses the same limits, so
`just smoke` sees prod behaviour.

If Coolify's own healthcheck is enabled, point it at `/-/versions.json`. Also check
that the host's Docker daemon rotates json-file logs (`max-size` / `max-file`).
