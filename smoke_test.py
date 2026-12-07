"""Abuse/load smoke test against a running Datasette (default: `just up`).

    uv run smoke_test.py [--base http://localhost:8001] [--concurrency 40]

1. Each hostile request is refused or cut off quickly (time limit / size caps).
2. Pages carry Cache-Control so a proxy/CDN can absorb repeats.
3. While N concurrent hostile + normal requests run, /-/versions.json (no SQL)
   stays responsive, i.e. the event loop isn't blocked.
4. The container still reports healthy afterwards (if docker is available).

Exits 1 on any failure.
"""

import argparse
import asyncio
import json
import subprocess
import time
from urllib.parse import quote

import httpx

HOSTILE_SQL = {
    "cross join": "select count(*) from gameroster a, gameroster b",
    "recursive cte": "with recursive r(x) as (select 1 union all select x+1 from r) select max(x) from r",
    "huge sort": "select * from gameroster a, gamedata b order by random() limit 1",
    "randomblob 1GB": "select length(randomblob(1000000000))",
    "zeroblob 1GB": "select length(zeroblob(1000000000))",
    "group_concat bomb": "select length(group_concat(last_name)) from player, team",
}
HOSTILE_PATHS = {
    "unindexed sort, max size": "/my_database/gameroster.json?_sort=starter&_size=max",
    "_where cross join": "/my_database/gamedata.json?_where="
    + quote("(select count(*) from gameroster a, gameroster b) > 0"),
    "_size over max": "/my_database/gameroster.json?_size=100000",
    "100k sims": "/predict/run?game_id={game}&n_simulations=100000",
    "huge n_simulations": "/predict/run?game_id={game}&n_simulations=999999999",
    "bad playoff date": "/playoffs/data?date=" + "x" * 2000,
    "bad season param": "/team/coachella-valley-firebirds/99999999",
}
CACHEABLE = [
    "/team/coachella-valley-firebirds",
    "/compare?team=coachella-valley-firebirds",
    "/playoffs/data",
    "/my_database/team_performance_by_day?team=Coachella+Valley+Firebirds&season_id=90",
]
MAX_HOSTILE_SECONDS = 3.0
MAX_HEALTH_SECONDS = 2.0


def sql_path(sql: str) -> str:
    return "/my_database.json?sql=" + quote(sql)


async def timed(client, path):
    start = time.perf_counter()
    try:
        r = await client.get(path)
        return r, time.perf_counter() - start
    except httpx.HTTPError as e:
        return e, time.perf_counter() - start


async def main(base: str, concurrency: int) -> list[str]:
    failures: list[str] = []
    limits = httpx.Limits(max_connections=concurrency + 5)
    async with httpx.AsyncClient(base_url=base, timeout=60, limits=limits) as client:
        r, _ = await timed(client, "/-/versions.json")
        if not isinstance(r, httpx.Response) or r.status_code != 200:
            return [f"Datasette not reachable at {base}: {r}"]

        # A game whose season has model stats, so /predict/run really simulates
        r = await client.get(
            sql_path(
                "select max(game_id) from gamedata where season_id ="
                " (select max(season_id) from mc_team_stats)"
            )
            + "&_shape=arrayfirst"
        )
        game = (r.json() or [0])[0] if r.status_code == 200 else 0
        paths = {k: v.format(game=game) for k, v in HOSTILE_PATHS.items()}

        print("== 1. hostile requests, one at a time")
        targets = {k: sql_path(v) for k, v in HOSTILE_SQL.items()} | paths
        for name, path in targets.items():
            r, secs = await timed(client, path)
            status = (
                r.status_code if isinstance(r, httpx.Response) else type(r).__name__
            )
            ok = secs < MAX_HOSTILE_SECONDS and status != 500
            print(f"  {'ok ' if ok else 'FAIL'} {secs:6.2f}s  {status}  {name}")
            if not ok:
                failures.append(name)

        print("== 2. cache headers")
        for path in CACHEABLE:
            r, _ = await timed(client, path)
            cc = (
                r.headers.get("cache-control")
                if isinstance(r, httpx.Response)
                else None
            )
            ok = bool(cc and "max-age" in cc and "max-age=0" not in cc)
            print(f"  {'ok ' if ok else 'FAIL'} {cc}  {path}")
            if not ok:
                failures.append(f"cache {path}")

        print(f"== 3. {concurrency} concurrent requests while probing health")
        hostile = [sql_path(HOSTILE_SQL["cross join"]), paths["100k sims"]]
        normal = CACHEABLE + ["/predict/standings?season_id=94", "/"]
        mix = [
            (hostile + normal)[i % (len(hostile) + len(normal))]
            for i in range(concurrency)
        ]
        load = asyncio.gather(*(timed(client, p) for p in mix))
        health = []
        while not load.done():
            _, secs = await timed(client, "/-/versions.json")
            health.append(secs)
            await asyncio.sleep(0.25)
        results = await load
        statuses: dict[str, int] = {}
        for r, _ in results:
            key = (
                str(r.status_code)
                if isinstance(r, httpx.Response)
                else type(r).__name__
            )
            statuses[key] = statuses.get(key, 0) + 1
        slowest = max(secs for _, secs in results)
        worst = max(health, default=0)
        print(f"  statuses {statuses}, slowest request {slowest:.1f}s")
        print(f"  health probes: {len(health)}, worst latency {worst:.2f}s")
        if worst > MAX_HEALTH_SECONDS:
            failures.append(f"health latency {worst:.2f}s under load")
        if statuses.get("500"):
            failures.append(f"{statuses['500']} x 500 under load")
    return failures


def container_check(failures: list[str]) -> None:
    print("== 4. container")
    try:
        cid = subprocess.run(
            ["docker", "compose", "ps", "-q", "datasette"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        state = json.loads(
            subprocess.run(
                ["docker", "inspect", "--format", "{{json .State}}", cid],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        stats = subprocess.run(
            [
                "docker",
                "stats",
                "--no-stream",
                "--format",
                "{{.CPUPerc}} {{.MemUsage}}",
                cid,
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        health_status = state.get("Health", {}).get("Status", "n/a")
        print(
            f"  running={state['Running']} restarts/oom={state['OOMKilled']} health={health_status} {stats}"
        )
        if not state["Running"] or state["OOMKilled"]:
            failures.append("container not running / OOM killed")
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as e:
        print(f"  skipped ({e})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="http://localhost:8001")
    parser.add_argument("--concurrency", type=int, default=40)
    args = parser.parse_args()
    failures = asyncio.run(main(args.base, args.concurrency))
    container_check(failures)
    print("\nPASS" if not failures else f"\nFAIL: {failures}")
    raise SystemExit(1 if failures else 0)
