"""Team season record and year-over-year comparison pages.

Routes (each page = one lookup query + one games query, both bounded):
  /team                         team/season picker
  /team/<slug>[/<season_id>]    season record (default: current season)
  /compare?team=<slug>&a=&b=    season a vs season b at the same games played
                                (default: current vs previous season)

All results come from the team_game_results view (see program.SCHEMA_SQL).
"""

import re
from datetime import date
from html import escape

from datasette import hookimpl
from datasette.database import QueryInterrupted
from datasette.utils.asgi import Response

CACHE_OK = {"Cache-Control": "public, max-age=3600"}
CACHE_ERR = {"Cache-Control": "public, max-age=300"}
SLUG_RE = re.compile(r"^[a-z0-9-]{1,60}$")
SEASON_RE = re.compile(r"^\d{1,4}$")

# One query for everything the pages need to resolve params: teams, regular
# seasons, and franchise eras (for relocations). ~200 small rows.
LOOKUP_SQL = """
SELECT 'team' AS kind, team_id AS id, name, active AS extra, NULL AS a, NULL AS b
FROM team
UNION ALL
SELECT 'season', season_id, season_name, start_date, NULL, NULL
FROM season WHERE career = 1 AND playoff = 0
UNION ALL
SELECT 'era', team_id, name, franchise_id, start_year, end_year
FROM franchise_history WHERE team_id IS NOT NULL
"""

GAMES_SQL = """
SELECT season_id, team_id, game_number, game_date, opponent_id, is_home,
       gf, ga, result, points
FROM team_game_results
WHERE season_id = :season AND team_id = :team
"""


# ---------------------------------------------------------------- pure logic


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def record(rows) -> str:
    """AHL-style W-L-OTL-SOL record string."""
    return "-".join(
        str(sum(1 for r in rows if r["result"] == k)) for k in ("W", "L", "OTL", "SOL")
    )


def streak(rows) -> str:
    """AHL standings streak as W-L-OTL-SOL, e.g. '1-0-1-0'.

    Matches the official feed: the longer of the current point streak (games
    since the last regulation loss) and the current winless streak (games
    since the last win). Verified against all 32 teams, 2026-12-06.
    """
    newest_first = [r["result"] for r in reversed(rows)]

    def run(stop):
        out = []
        for result in newest_first:
            if result == stop:
                break
            out.append({"result": result})
        return out

    points_run, winless_run = run("L"), run("W")
    return record(points_run if len(points_run) >= len(winless_run) else winless_run)


def summarize(rows) -> dict:
    """Season summary from team_game_results rows ordered by game_number."""
    gp = len(rows)
    pts = sum(r["points"] for r in rows)
    gf = sum(r["gf"] for r in rows)
    ga = sum(r["ga"] for r in rows)
    count = {
        k: sum(1 for r in rows if r["result"] == k)
        for k in ("W", "L", "OTL", "SOL", "T")
    }
    return {
        "gp": gp,
        "w": count["W"],
        "l": count["L"],
        "otl": count["OTL"],
        "sol": count["SOL"],
        "t": count["T"],
        "pts": pts,
        "pts_pct": round(pts / (2 * gp), 3) if gp else 0.0,
        "gf": gf,
        "ga": ga,
        "diff": gf - ga,
        "home": record([r for r in rows if r["is_home"]]),
        "away": record([r for r in rows if not r["is_home"]]),
        "last10": record(rows[-10:]),
        "streak": streak(rows) if rows else "0-0-0-0",
    }


def align(rows_a, rows_b):
    """Truncate both seasons to the same number of games played.

    If one side has no games (new team, unmapped relocation, season not
    started) there is nothing to align with, so the other is kept whole.
    """
    if not rows_a or not rows_b:
        return rows_a, rows_b, max(len(rows_a), len(rows_b))
    n = min(len(rows_a), len(rows_b))
    return rows_a[:n], rows_b[:n], n


def predecessor(team_id: int, year_a: int, year_b: int, eras) -> int:
    """team_id that represented team_id's franchise in the season starting year_b.

    Uses the franchise era team_id held in year_a, so a relocated team
    (Bridgeport Islanders -> Hamilton Hammers) maps back to its old identity,
    and a re-used team_id in another franchise (Utica 390) doesn't confuse it.
    Falls back to the same team_id when franchise_history has no answer.
    """

    def covers(era, year):
        return era["start_year"] <= year and (
            era["end_year"] is None or year < era["end_year"]
        )

    mine = [e for e in eras if e["team_id"] == team_id and covers(e, year_a)]
    if not mine:
        return team_id
    franchise = mine[0]["franchise_id"]
    for era in eras:
        if era["franchise_id"] == franchise and covers(era, year_b):
            return era["team_id"]
    return team_id


def current_and_previous(seasons, today: str):
    """Latest regular season that has started, and the one before it."""
    started = sorted(
        (s for s in seasons if s["start_date"] and s["start_date"] <= today),
        key=lambda s: s["start_date"],
    )
    if not started:
        return None, None
    return started[-1], (started[-2] if len(started) > 1 else None)


def cumulative_points(rows) -> list[int]:
    total, out = 0, []
    for r in rows:
        total += r["points"]
        out.append(total)
    return out


def points_chart(series) -> str:
    """Inline SVG: cumulative points by game number, one line per season.

    series = [(label, points_list, color_var, dash)]; 2px lines, legend +
    direct end labels, <title> tooltips on oversized hit targets.
    """
    w, h, left, right, top, bottom = 720, 300, 40, 150, 12, 32
    max_x = max([len(p) for _, p, _, _ in series] + [1])
    max_y = max([p[-1] for _, p, _, _ in series if p] + [2])
    max_y = ((max_y + 9) // 10) * 10

    def x(i):
        return left + (w - left - right) * i / max_x

    def y(v):
        return top + (h - top - bottom) * (1 - v / max_y)

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="points-chart" role="img" aria-label="Cumulative points by game number">',
    ]
    for v in range(0, max_y + 1, max(10, max_y // 5 // 10 * 10)):
        parts.append(
            f'<line x1="{left}" x2="{w - right}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="grid"/>'
            f'<text x="{left - 6}" y="{y(v) + 4:.1f}" class="tick" text-anchor="end">{v}</text>'
        )
    for g in range(0, max_x + 1, 10):
        parts.append(
            f'<text x="{x(g):.1f}" y="{h - bottom + 16}" class="tick" text-anchor="middle">{g}</text>'
        )
    parts.append(
        f'<text x="{(left + w - right) / 2}" y="{h - 2}" class="tick" text-anchor="middle">Game number</text>'
    )
    for label, pts, color, dash in series:
        if not pts:
            continue
        coords = [(x(0), y(0))] + [(x(i + 1), y(p)) for i, p in enumerate(pts)]
        path = " ".join(f"{cx:.1f},{cy:.1f}" for cx, cy in coords)
        dash_attr = ' stroke-dasharray="6 4"' if dash else ""
        parts.append(
            f'<polyline points="{path}" fill="none" stroke="var({color})" '
            f'stroke-width="2" stroke-linejoin="round"{dash_attr}/>'
        )
        for i, p in enumerate(pts):
            parts.append(
                f'<circle cx="{x(i + 1):.1f}" cy="{y(p):.1f}" r="7" class="hit">'
                f"<title>{escape(label)} · game {i + 1}: {p} pts</title></circle>"
            )
        ex, ey = coords[-1]
        parts.append(
            f'<circle cx="{ex:.1f}" cy="{ey:.1f}" r="4" fill="var({color})" stroke="var(--surface)" stroke-width="2"/>'
            f'<text x="{ex + 8:.1f}" y="{ey + 4:.1f}" class="end-label">{escape(label)}: {pts[-1]}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------- routes


@hookimpl
def menu_links(datasette, actor):
    return [
        {"href": "/team", "label": "Team Seasons"},
        {"href": "/compare", "label": "Compare Seasons"},
    ]


@hookimpl
def register_routes():
    return [
        (r"^/team$", team_index),
        (r"^/team/(?P<slug>[^/]+)$", team_season_view),
        (r"^/team/(?P<slug>[^/]+)/(?P<season>[^/]+)$", team_season_view),
        (r"^/compare$", compare_view),
    ]


async def _lookups(db):
    rows = (await db.execute(LOOKUP_SQL)).rows
    teams = [
        {
            "team_id": r["id"],
            "name": r["name"],
            "active": r["extra"],
            "slug": slugify(r["name"] or ""),
        }
        for r in rows
        if r["kind"] == "team"
    ]
    seasons = [
        {"season_id": r["id"], "name": r["name"], "start_date": r["extra"]}
        for r in rows
        if r["kind"] == "season"
    ]
    eras = [
        {
            "team_id": r["id"],
            "franchise_id": r["extra"],
            "start_year": r["a"],
            "end_year": r["b"],
        }
        for r in rows
        if r["kind"] == "era"
    ]
    seasons.sort(key=lambda s: s["start_date"] or "", reverse=True)
    teams.sort(key=lambda t: t["name"] or "")
    return teams, seasons, eras


def _find_team(teams, slug):
    if not slug or not SLUG_RE.match(slug):
        return None
    if slug.isdigit():
        return next((t for t in teams if t["team_id"] == int(slug)), None)
    return next((t for t in teams if t["slug"] == slug), None)


def _find_season(seasons, value):
    if not value or not SEASON_RE.match(value):
        return None
    return next((s for s in seasons if s["season_id"] == int(value)), None)


async def _games(db, season_id, team_id):
    rows = (await db.execute(GAMES_SQL, {"season": season_id, "team": team_id})).rows
    return sorted((dict(r) for r in rows), key=lambda r: r["game_number"])


async def _render(datasette, request, template, context, status=200):
    html = await datasette.render_template(template, context, request=request)
    return Response.html(
        html, status=status, headers=CACHE_OK if status == 200 else CACHE_ERR
    )


async def _error(datasette, request, teams, seasons, message, status):
    return await _render(
        datasette,
        request,
        "team_season.html",
        {
            "error": message,
            "teams": teams,
            "seasons": seasons,
            "team": None,
            "season": None,
        },
        status,
    )


async def team_index(request, datasette):
    db = datasette.get_database()
    teams, seasons, _ = await _lookups(db)
    team = _find_team(teams, request.args.get("team"))
    if team:
        season = _find_season(seasons, request.args.get("season"))
        suffix = f"/{season['season_id']}" if season else ""
        return Response.redirect(f"/team/{team['slug']}{suffix}")
    return await _render(
        datasette,
        request,
        "team_season.html",
        {
            "teams": teams,
            "seasons": seasons,
            "team": None,
            "season": None,
            "error": None,
        },
    )


async def team_season_view(request, datasette):
    db = datasette.get_database()
    teams, seasons, _ = await _lookups(db)
    team = _find_team(teams, request.url_vars["slug"])
    if not team:
        return await _error(datasette, request, teams, seasons, "Unknown team", 404)
    if "season" in request.url_vars:
        season = _find_season(seasons, request.url_vars["season"])
        if not season:
            return await _error(
                datasette, request, teams, seasons, "Unknown regular season", 404
            )
    else:
        season, _ = current_and_previous(seasons, date.today().isoformat())
        if not season:
            return await _error(
                datasette, request, teams, seasons, "No seasons loaded", 404
            )
    try:
        games = await _games(db, season["season_id"], team["team_id"])
    except QueryInterrupted:
        return await _error(
            datasette, request, teams, seasons, "Query took too long", 503
        )
    names = {t["team_id"]: t["name"] for t in teams}
    for g in games:
        g["opponent"] = names.get(g["opponent_id"], f"Team {g['opponent_id']}")
    return await _render(
        datasette,
        request,
        "team_season.html",
        {
            "teams": teams,
            "seasons": seasons,
            "team": team,
            "season": season,
            "summary": summarize(games),
            "games": games,
            "error": None,
        },
    )


async def compare_view(request, datasette):
    db = datasette.get_database()
    teams, seasons, eras = await _lookups(db)
    context = {"teams": teams, "seasons": seasons, "team": None, "error": None}
    slug = request.args.get("team")
    if not slug:
        return await _render(datasette, request, "team_compare.html", context)

    team = _find_team(teams, slug)
    current, previous = current_and_previous(seasons, date.today().isoformat())
    season_a = (
        _find_season(seasons, request.args.get("a"))
        if request.args.get("a")
        else current
    )
    season_b = (
        _find_season(seasons, request.args.get("b"))
        if request.args.get("b")
        else previous
    )
    if not team or not season_a or not season_b:
        context["error"] = "Unknown team or season"
        return await _render(datasette, request, "team_compare.html", context, 404)

    year_a = int(season_a["start_date"][:4])
    year_b = int(season_b["start_date"][:4])
    team_b_id = predecessor(team["team_id"], year_a, year_b, eras)
    try:
        games_a = await _games(db, season_a["season_id"], team["team_id"])
        games_b = await _games(db, season_b["season_id"], team_b_id)
    except QueryInterrupted:
        context["error"] = "Query took too long"
        return await _render(datasette, request, "team_compare.html", context, 503)

    aligned_a, aligned_b, n = align(games_a, games_b)
    sum_a, sum_b = summarize(aligned_a), summarize(aligned_b)
    names = {t["team_id"]: t["name"] for t in teams}
    label_a, label_b = season_a["name"].split()[0], season_b["name"].split()[0]
    chart = points_chart(
        [
            (label_a, cumulative_points(games_a), "--series-1", False),
            (label_b, cumulative_points(games_b), "--series-2", True),
        ]
    )
    numeric = ("gp", "w", "l", "otl", "sol", "pts", "pts_pct", "gf", "ga", "diff")
    deltas = {k: round(sum_a[k] - sum_b[k], 3) for k in numeric}
    context.update(
        {
            "team": team,
            "team_b_name": names.get(team_b_id, f"Team {team_b_id}"),
            "season_a": season_a,
            "season_b": season_b,
            "label_a": label_a,
            "label_b": label_b,
            "n": n,
            "gp_a": len(games_a),
            "gp_b": len(games_b),
            "sum_a": sum_a,
            "sum_b": sum_b,
            "deltas": deltas,
            "chart": chart,
            "points_a": cumulative_points(games_a),
            "points_b": cumulative_points(games_b),
        }
    )
    return await _render(datasette, request, "team_compare.html", context)
