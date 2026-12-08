import asyncio
from pathlib import Path

from datasette.app import Datasette

from plugins.hardening import PreviewLimiter, take

ROOT = Path(__file__).resolve().parent.parent


def statuses(monkeypatch, preview, paths, headers=None):
    if preview:
        monkeypatch.setenv("AHL_PREVIEW", "1")
    else:
        monkeypatch.delenv("AHL_PREVIEW", raising=False)
    ds = Datasette(memory=True, plugins_dir=str(ROOT / "plugins"))

    async def run():
        return [
            (await ds.client.get(p, headers=headers or {})).status_code for p in paths
        ]

    return asyncio.run(run())


def test_take_spends_burst_then_refills():
    buckets = {}
    assert all(take(buckets, "ip", 10, 3, 0.0) for _ in range(3))
    assert not take(buckets, "ip", 10, 3, 0.0)
    assert take(buckets, "ip", 10, 3, 0.1)  # one token back after 0.1 s at 10/s


def test_preview_limits_one_ip(monkeypatch):
    got = statuses(
        monkeypatch, True, ["/-/versions.json"] * 50, {"x-forwarded-for": "1.2.3.4"}
    )
    assert got[:40] == [200] * 40  # burst
    assert 429 in got[40:]


def test_preview_trusts_only_the_last_forwarded_hop(monkeypatch):
    # A client can't dodge the limit by sending its own X-Forwarded-For:
    # Traefik appends the real address last.
    paths = ["/-/versions.json"] * 50
    got = statuses(monkeypatch, True, paths, {"x-forwarded-for": "9.9.9.9, 1.2.3.4"})
    assert 429 in got


def test_preview_sql_has_its_own_lower_limit(monkeypatch):
    sql = ["/_memory.json?sql=select+1"] * 8
    got = statuses(
        monkeypatch, True, sql + ["/-/versions.json"], {"x-forwarded-for": "1.2.3.4"}
    )
    assert got[:5] == [200] * 5
    assert 429 in got[5:8]
    assert got[8] == 200  # other requests use a separate bucket


def test_health_check_without_proxy_header_is_never_limited(monkeypatch):
    assert set(statuses(monkeypatch, True, ["/-/versions.json"] * 60)) == {200}


def test_no_limits_outside_previews(monkeypatch):
    got = statuses(
        monkeypatch, False, ["/-/versions.json"] * 60, {"x-forwarded-for": "1.2.3.4"}
    )
    assert set(got) == {200}


def test_inflight_cap_per_ip():
    release = asyncio.Event()

    async def slow_app(scope, receive, send):
        await release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    limiter = PreviewLimiter(slow_app)
    scope = {
        "type": "http",
        "headers": [(b"x-forwarded-for", b"1.2.3.4")],
        "query_string": b"",
    }

    async def one():
        sent = []

        async def send(message):
            sent.append(message)

        await limiter(scope, None, send)
        return sent[0]["status"]

    async def run():
        tasks = [asyncio.create_task(one()) for _ in range(5)]
        await asyncio.sleep(0)  # let all five reach the limiter
        release.set()
        return sorted(await asyncio.gather(*tasks))

    assert asyncio.run(run()) == [200, 200, 200, 200, 429]
    assert limiter.inflight == {} and limiter.total == 0  # counters released
