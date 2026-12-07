"""Result logic, season alignment, and param validation for team season pages."""

import asyncio
import sqlite3
from pathlib import Path

import pytest
import yaml
from datasette.app import Datasette

import program
from plugins.playoff_predictor_plugin import _parse_date
from plugins.team_seasons import align, predecessor, streak, summarize

ROOT = Path(__file__).parent.parent

FIREBIRDS, BRIDGEPORT, HAMILTON, EMPTY = 445, 317, 457, 500

# (game_id, season_id, date, home, away, home_score, away_score, status)
GAMES = [
    # 2025-26 regular season (90), Firebirds: W, L, OTL, SOL, W(SO), L(2OT)
    (1, 90, "2025-10-10", FIREBIRDS, BRIDGEPORT, 3, 1, "Final"),
    (2, 90, "2025-10-11", BRIDGEPORT, FIREBIRDS, 4, 2, "Final"),
    (3, 90, "2025-10-12", FIREBIRDS, BRIDGEPORT, 2, 3, "Final OT"),
    (4, 90, "2025-10-13", BRIDGEPORT, FIREBIRDS, 3, 2, "Final SO"),
    (5, 90, "2025-10-14", FIREBIRDS, BRIDGEPORT, 4, 3, "Final SO"),
    (6, 90, "2025-10-15", BRIDGEPORT, FIREBIRDS, 2, 1, "Final 2OT"),
    # 2026 playoffs (92) and all-star (91): excluded from the view
    (7, 92, "2026-04-25", FIREBIRDS, BRIDGEPORT, 1, 2, "Final OT"),
    (8, 91, "2026-02-11", FIREBIRDS, BRIDGEPORT, 2, 2, "Final SO"),
    # 2026-27 regular season (94): out-of-order ids, plus an unplayed game
    (12, 94, "2026-10-05", FIREBIRDS, HAMILTON, 5, 2, "Final"),
    (11, 94, "2026-10-03", HAMILTON, FIREBIRDS, 3, 2, "Final OT"),
    (13, 94, "2026-10-07", FIREBIRDS, HAMILTON, 1, 4, "Final"),
    (14, 94, "2026-12-30", FIREBIRDS, HAMILTON, 0, 0, "7:00 pm PST"),
]


@pytest.fixture(scope="module")
def db_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("db") / "my_database.db"
    conn = sqlite3.connect(path)
    # Build tables + view through the same path program.py uses
    conn.executescript(
        """
        CREATE TABLE team (team_id INTEGER PRIMARY KEY, team_code TEXT, active BOOLEAN,
                           name TEXT, city TEXT, nickname TEXT);
        CREATE TABLE season (season_id INTEGER PRIMARY KEY, season_name TEXT, shortname TEXT,
                             career BOOLEAN, playoff BOOLEAN, start_date DATE, end_date DATE);
        CREATE TABLE franchise_history (history_id INTEGER PRIMARY KEY, franchise_id INTEGER,
            team_id INTEGER, team_code TEXT, active BOOLEAN, name TEXT, city TEXT,
            nickname TEXT, start_year INTEGER, end_year INTEGER);
        """
    )
    conn.close()
    cwd = Path.cwd()
    import os

    os.chdir(path.parent)
    try:
        program.init_database().close()
    finally:
        os.chdir(cwd)

    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO team (team_id, active, name) VALUES (?, ?, ?)",
        [
            (FIREBIRDS, 1, "Coachella Valley Firebirds"),
            (BRIDGEPORT, 0, "Bridgeport Islanders"),
            (HAMILTON, 1, "Hamilton Hammers"),
            (EMPTY, 1, "Expansion Team"),
        ],
    )
    conn.executemany(
        "INSERT INTO season VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (90, "2025-26 Regular Season", "2025-26", 1, 0, "2025-10-07", "2026-04-19"),
            (91, "2026 All-Star Challenge", "26 AS", 0, 0, "2026-02-10", "2026-02-12"),
            (92, "2026 Calder Cup Playoffs", "26 PO", 1, 1, "2026-04-20", "2026-06-28"),
            (94, "2026-27 Regular Season", "2026-27", 1, 0, "2026-10-01", "2027-04-11"),
        ],
    )
    conn.executemany(
        "INSERT INTO gamedata (game_id, season_id, game_date, home_team_id, away_team_id,"
        " home_team_score, away_team_score, game_status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(g[0], g[1], g[2], g[3], g[4], g[5], g[6], g[7]) for g in GAMES],
    )
    conn.executemany(
        "INSERT INTO franchise_history (franchise_id, team_id, name, start_year, end_year)"
        " VALUES (?, ?, ?, ?, ?)",
        [
            (18, BRIDGEPORT, "Bridgeport Islanders", 2021, 2026),
            (18, HAMILTON, "Hamilton Hammers", 2026, None),
            (60, FIREBIRDS, "Coachella Valley Firebirds", 2022, None),
        ],
    )
    conn.commit()
    conn.close()
    return path


def results(db_path, season_id, team_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM team_game_results WHERE season_id = ? AND team_id = ?"
        " ORDER BY game_number",
        [season_id, team_id],
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ------------------------------------------------------------ the view


def test_result_classification(db_path):
    rows = results(db_path, 90, FIREBIRDS)
    assert [r["result"] for r in rows] == ["W", "L", "OTL", "SOL", "W", "OTL"]
    assert [r["points"] for r in rows] == [2, 0, 1, 1, 2, 1]
    assert [r["is_home"] for r in rows] == [1, 0, 1, 0, 1, 0]


def test_view_is_symmetric(db_path):
    rows = results(db_path, 90, BRIDGEPORT)
    assert [r["result"] for r in rows] == ["L", "W", "W", "W", "SOL", "W"]


def test_excludes_playoffs_allstar_and_unplayed(db_path):
    conn = sqlite3.connect(db_path)
    seasons = {r[0] for r in conn.execute("SELECT season_id FROM team_game_results")}
    games = {r[0] for r in conn.execute("SELECT game_id FROM team_game_results")}
    conn.close()
    assert seasons == {90, 94}
    assert 14 not in games


def test_game_number_follows_date_not_id(db_path):
    rows = results(db_path, 94, FIREBIRDS)
    assert [(r["game_number"], r["game_id"]) for r in rows] == [
        (1, 11),
        (2, 12),
        (3, 13),
    ]


def test_schema_is_idempotent(db_path):
    conn = sqlite3.connect(db_path)
    program.apply_views_and_indexes(conn)
    program.apply_views_and_indexes(conn)
    plan = " ".join(
        r[3]
        for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM team_game_results"
            " WHERE team_id = 445 AND season_id = 94"
        )
    )
    conn.close()
    assert "idx_gamedata_home_season" in plan
    assert "idx_gamedata_away_season" in plan


# ------------------------------------------------------------ pure logic


def g(result, home=True, gf=3, ga=2):
    points = {"W": 2, "L": 0}.get(result, 1)
    return {"result": result, "is_home": home, "gf": gf, "ga": ga, "points": points}


def test_summarize():
    rows = [g("W"), g("L", home=False, gf=1, ga=4), g("OTL"), g("SOL", home=False)]
    s = summarize(rows)
    assert (s["gp"], s["w"], s["l"], s["otl"], s["sol"], s["pts"]) == (4, 1, 1, 1, 1, 4)
    assert s["pts_pct"] == 0.5
    assert (s["gf"], s["ga"], s["diff"]) == (10, 10, 0)
    assert (s["home"], s["away"]) == ("1-0-1-0", "0-1-0-1")


def test_summarize_empty():
    s = summarize([])
    assert (s["gp"], s["pts"], s["pts_pct"], s["streak"]) == (0, 0, 0.0, "0-0-0-0")


def test_last10_uses_most_recent_games():
    rows = [g("L")] * 5 + [g("W")] * 10
    assert summarize(rows)["last10"] == "10-0-0-0"


@pytest.mark.parametrize(
    ("oldest_to_newest", "expected"),
    [
        (["L", "OTL", "W"], "1-0-1-0"),  # Firebirds 2026-12-06: point streak
        (["W", "OTL", "L"], "0-1-1-0"),  # Tucson: winless streak is longer
        (["L", "SOL", "W", "W", "OTL"], "2-0-1-1"),  # Abbotsford: point streak longer
        (["W", "W", "L", "L"], "0-2-0-0"),
        (["W", "W", "W"], "3-0-0-0"),
    ],
)
def test_streak_matches_official_format(oldest_to_newest, expected):
    assert streak([g(r) for r in oldest_to_newest]) == expected


def test_align_same_point_in_season():
    current, previous = [g("W")] * 3, [g("L")] * 5
    a, b, n = align(current, previous)
    assert n == 3 and len(a) == 3 and len(b) == 3


def test_align_when_one_season_is_empty():
    a, b, n = align([], [g("W")] * 5)
    assert (len(a), len(b), n) == (0, 5, 5)
    a, b, n = align([g("W")] * 3, [])
    assert (len(a), len(b), n) == (3, 0, 3)


ERAS = [
    {"franchise_id": 18, "team_id": 317, "start_year": 2021, "end_year": 2026},
    {"franchise_id": 18, "team_id": 457, "start_year": 2026, "end_year": None},
    # team 390 appears in two franchises (Utica relocated, then reused id)
    {"franchise_id": 2, "team_id": 390, "start_year": 2013, "end_year": 2021},
    {"franchise_id": 2, "team_id": 440, "start_year": 2021, "end_year": None},
    {"franchise_id": 4, "team_id": 390, "start_year": 2021, "end_year": None},
]


def test_predecessor_relocation():
    assert predecessor(457, 2026, 2025, ERAS) == 317


def test_predecessor_same_team():
    assert predecessor(317, 2025, 2024, ERAS) == 317


def test_predecessor_uses_current_era_franchise():
    assert predecessor(440, 2021, 2020, ERAS) == 390
    assert predecessor(390, 2025, 2024, ERAS) == 390


def test_predecessor_falls_back_without_history():
    assert predecessor(999, 2026, 2025, ERAS) == 999


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-04-20", "2026-04-20"),
        ("2026-4-20", None),
        ("../../etc", None),
        ("2026-02-30", None),
        ("x" * 5000, None),
        (None, None),
    ],
)
def test_playoff_date_param(value, expected):
    assert _parse_date(value) == expected


# ------------------------------------------------------------ routes


@pytest.fixture(scope="module")
def client(db_path):
    ds = Datasette(
        files=[str(db_path)],
        plugins_dir=str(ROOT / "plugins"),
        template_dir=str(ROOT / "plugins" / "templates"),
        metadata=yaml.safe_load((ROOT / "metadata.yaml").read_text()),
        settings={"sql_time_limit_ms": 500},
    )

    def get(path):
        return asyncio.run(ds.client.get(path))

    return get


def test_team_page(client):
    r = client("/team/coachella-valley-firebirds/90")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "public, max-age=3600"
    assert "3-1-1-1" not in r.text  # sanity: record format is W-L-OTL-SOL
    assert "2-1-2-1" in r.text  # 2025-26 record
    assert "<td><strong>7</strong></td>" in r.text  # points


def test_team_page_default_season_and_id_slug(client):
    r = client(f"/team/{FIREBIRDS}")
    assert r.status_code == 200
    assert "2026-27 Regular Season" in r.text


def test_team_with_no_games(client):
    r = client("/team/expansion-team/94")
    assert r.status_code == 200
    assert "No games played yet" in r.text


@pytest.mark.parametrize(
    "path",
    [
        "/team/no-such-team",
        "/team/coachella-valley-firebirds/92",  # playoff season
        "/team/coachella-valley-firebirds/91",  # all-star
        "/team/coachella-valley-firebirds/99999",
        "/team/coachella-valley-firebirds/abc",
        "/team/" + "a" * 500,
        "/team/%3Cscript%3Ealert(1)%3C%2Fscript%3E",
        "/compare?team=no-such-team",
        "/compare?team=coachella-valley-firebirds&a=abc",
        "/compare?team=coachella-valley-firebirds&b=92",
        "/compare?team=coachella-valley-firebirds&a=" + "9" * 50,
    ],
)
def test_bad_params_404_without_queries(client, path):
    r = client(path)
    assert r.status_code == 404
    assert r.headers["cache-control"] == "public, max-age=300"
    assert "alert(1)" not in r.text


def test_picker_redirect(client):
    r = client("/team?team=hamilton-hammers&season=94")
    assert r.status_code == 302
    assert r.headers["location"] == "/team/hamilton-hammers/94"


def test_compare_defaults_and_alignment(client):
    r = client("/compare?team=coachella-valley-firebirds")
    assert r.status_code == 200
    assert "after <strong>3</strong> games" in r.text
    assert "<svg" in r.text


def test_compare_relocated_team(client):
    r = client("/compare?team=hamilton-hammers&a=94&b=90")
    assert r.status_code == 200
    assert "shown as <strong>Bridgeport Islanders</strong>" in r.text


def test_compare_no_games(client):
    r = client("/compare?team=expansion-team")
    assert r.status_code == 200
    assert "No games to compare yet" in r.text


def test_yoy_canned_query(client):
    r = client(
        "/my_database/yoy_performance.json?_shape=array&team=Coachella+Valley+Firebirds"
    )
    rows = r.json()
    assert [(x["season_id"], x["Games"], x["Points"]) for x in rows] == [
        (94, 3, 3),
        (90, 3, 3),
    ]


def test_team_performance_canned_query(client):
    r = client(
        "/my_database/team_performance_by_day.json?_shape=array"
        "&team=Coachella+Valley+Firebirds&season_id=90"
    )
    last = r.json()[-1]
    assert (last["wins"], last["losses"], last["otl"], last["sol"], last["points"]) == (
        2,
        1,
        2,
        1,
        7,
    )


def test_blob_bomb_is_rejected(client):
    r = client("/my_database.json?sql=select+length(randomblob(1000000000))")
    assert r.status_code == 400
    assert "too big" in r.text
