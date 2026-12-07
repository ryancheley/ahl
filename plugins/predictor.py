"""Datasette plugin for Monte Carlo game outcome prediction.

Provides routes and UI for predicting AHL game outcomes using cached team stats
and official bias computations.
"""

import asyncio
import json
import os
import sys
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

# Import from parent directory
sys.path.insert(0, str(Path(__file__).parent.parent))

from datasette import hookimpl
from datasette.utils.asgi import Response

from monte_carlo import (
    HOME_OT_WIN_PCT,
    GameParams,
    SimConfig,
    compute_official_bias,
    run_simulation,
)

# Monte Carlo work is CPU-bound: run one simulation job at a time, in a thread,
# so anonymous traffic can't pin every core or stall the event loop.
_sim_lock = asyncio.Lock()
CACHE_HEADERS = {"Cache-Control": "public, max-age=3600"}

LEAGUE_HOME_WIN_PCT = 0.5361


async def _check_stats_freshness(datasette):
    """Check if cached team stats are stale (> 24h). If so, trigger retrain."""
    if os.environ.get("AHL_PREVIEW"):
        return  # retrain.py writes /data/my_database.db; previews must not
    try:
        db = datasette.get_database("my_database")
        result = await db.execute(
            "SELECT MAX(computed_at) as latest FROM mc_team_stats"
        )
        row = result.rows[0] if result.rows else None

        if not row or not row["latest"]:
            # No stats yet, run init and train
            _run_retrain(datasette)
            return

        latest_str = row["latest"]
        latest = datetime.fromisoformat(latest_str)
        now = datetime.now(UTC)
        hours_ago = (now - latest).total_seconds() / 3600

        if hours_ago > 24:
            _run_retrain(datasette)
    except Exception as e:  # noqa: BLE001
        # Silently fail on startup check - don't crash datasette
        print(f"[MC] Stats freshness check failed: {e}")


def _run_retrain(datasette):
    """Run retrain subprocess (simplified version)."""
    import subprocess

    try:
        subprocess.run(
            ["uv", "run", "retrain.py", "train"],
            cwd=str(Path(__file__).parent.parent),
            timeout=60,
            capture_output=True,
            check=False,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[MC] Retrain failed: {e}")


@hookimpl
def menu_links(datasette, actor):
    """Add predictor links to main navigation menu."""
    return [
        {"href": "/predict", "label": "Game Predictor"},
        {"href": "/predict/standings", "label": "Season Predictor"},
    ]


@hookimpl
def startup(datasette):
    """Check stats freshness on startup."""

    async def _startup():
        await _check_stats_freshness(datasette)

    return _startup()


@hookimpl
def register_routes():
    """Register custom routes for the predictor."""
    return [
        (r"^/predict$", predict_view),
        (r"^/predict/run$", predict_run_view),
        (r"^/predict/games$", predict_games_api),
        (r"^/predict/standings$", predict_standings_view),
    ]


async def predict_view(request, datasette):
    """GET /predict - Render the game selection form."""
    db = datasette.get_database("my_database")

    # Fetch seasons (career=1, playoff=0, regular season only)
    seasons_result = await db.execute(
        """
        SELECT season_id, season_name
        FROM season
        WHERE career = 1 AND playoff = 0
        ORDER BY season_id DESC
        """
    )
    seasons = seasons_result.rows

    # Default to season 90 if available
    default_season_id = 90
    if not seasons:
        default_season_id = None
    else:
        # Check if season 90 exists
        season_90 = [s for s in seasons if s["season_id"] == 90]
        if season_90:
            default_season_id = 90
        else:
            default_season_id = seasons[0]["season_id"]

    # Fetch games for default season (both completed and upcoming)
    games = []
    teams = []
    if default_season_id:
        # Get season date range
        season_info = await db.execute(
            """
            SELECT start_date, end_date FROM season WHERE season_id = ?
            """,
            [default_season_id],
        )
        season_dates = season_info.rows[0] if season_info.rows else None

        # Fetch teams active in this season (from both completed and scheduled games)
        teams_result = await db.execute(
            """
            SELECT DISTINCT t.team_id, t.name
            FROM team t
            WHERE t.team_id IN (
                SELECT DISTINCT home_team_id FROM gamedata WHERE season_id = ?
                UNION
                SELECT DISTINCT away_team_id FROM gamedata WHERE season_id = ?
                UNION
                SELECT DISTINCT home_team_id FROM scheduled_games sg
                WHERE sg.game_date >= (SELECT start_date FROM season WHERE season_id = ?)
                  AND sg.game_date <= (SELECT end_date FROM season WHERE season_id = ?)
                UNION
                SELECT DISTINCT away_team_id FROM scheduled_games sg
                WHERE sg.game_date >= (SELECT start_date FROM season WHERE season_id = ?)
                  AND sg.game_date <= (SELECT end_date FROM season WHERE season_id = ?)
            )
            ORDER BY t.name
            """,
            [
                default_season_id,
                default_season_id,
                default_season_id,
                default_season_id,
                default_season_id,
                default_season_id,
            ],
        )
        teams = teams_result.rows

        # Completed games
        completed = await db.execute(
            """
            SELECT
                g.game_id,
                g.season_id,
                g.game_date,
                g.game_status,
                g.home_team_id,
                g.away_team_id,
                ht.name as home_team,
                at.name as away_team,
                g.home_team_score,
                g.away_team_score,
                'completed' as game_type
            FROM gamedata g
            LEFT JOIN team ht ON g.home_team_id = ht.team_id
            LEFT JOIN team at ON g.away_team_id = at.team_id
            WHERE g.season_id = ?
            ORDER BY g.game_date DESC
            LIMIT 100
            """,
            [default_season_id],
        )

        # Upcoming games (scheduled but not yet played)
        # Use the season date range to find games instead of LEFT JOIN
        # Exclude games that are already in gamedata (have been played)
        upcoming_games = []
        if season_dates:
            upcoming = await db.execute(
                """
                SELECT
                    sg.game_id,
                    sg.game_date,
                    sg.home_team_id,
                    sg.away_team_id,
                    ht.name as home_team,
                    at.name as away_team
                FROM scheduled_games sg
                LEFT JOIN team ht ON sg.home_team_id = ht.team_id
                LEFT JOIN team at ON sg.away_team_id = at.team_id
                WHERE sg.game_date >= ? AND sg.game_date <= ?
                  AND sg.game_id NOT IN (SELECT DISTINCT game_id FROM gamedata)
                ORDER BY sg.game_date ASC
                """,
                [season_dates["start_date"], season_dates["end_date"]],
            )

            upcoming_games = [
                {
                    "game_id": row["game_id"],
                    "season_id": default_season_id,
                    "game_date": row["game_date"],
                    "game_status": "Upcoming",
                    "home_team_id": row["home_team_id"],
                    "away_team_id": row["away_team_id"],
                    "home_team": row["home_team"],
                    "away_team": row["away_team"],
                    "home_team_score": None,
                    "away_team_score": None,
                    "game_type": "upcoming",
                }
                for row in upcoming.rows
            ]

        # Put upcoming games first (in ascending order), then completed games (most recent first)
        games = upcoming_games + completed.rows

    html = await datasette.render_template(
        "predictor.html",
        {
            "seasons": seasons,
            "default_season_id": default_season_id,
            "games": games,
            "teams": teams,
        },
        request=request,
    )
    return Response.html(html)


async def predict_games_api(request, datasette):
    """GET /predict/games?season_id=X - Return games and teams for a season as JSON."""
    try:
        query_string = request.scope.get("query_string", b"").decode("utf-8")
        params = urllib.parse.parse_qs(query_string)
        season_id = int(params.get("season_id", [""])[0])

        if not season_id:
            return Response.json({"error": "Missing season_id"}, status=400)
    except ValueError, IndexError:
        return Response.json({"error": "Invalid season_id"}, status=400)

    db = datasette.get_database("my_database")

    # Get season date range
    season_info = await db.execute(
        """
        SELECT start_date, end_date FROM season WHERE season_id = ?
        """,
        [season_id],
    )
    season_dates = season_info.rows[0] if season_info.rows else None

    if not season_dates:
        return Response.json({"error": "Season not found"}, status=404)

    # Fetch completed games
    completed = await db.execute(
        """
        SELECT
            g.game_id,
            g.season_id,
            g.game_date,
            g.game_status,
            g.home_team_id,
            g.away_team_id,
            ht.name as home_team,
            at.name as away_team,
            g.home_team_score,
            g.away_team_score,
            'completed' as game_type
        FROM gamedata g
        LEFT JOIN team ht ON g.home_team_id = ht.team_id
        LEFT JOIN team at ON g.away_team_id = at.team_id
        WHERE g.season_id = ?
        ORDER BY g.game_date DESC
        LIMIT 100
        """,
        [season_id],
    )

    # Fetch upcoming games
    upcoming = await db.execute(
        """
        SELECT
            sg.game_id,
            sg.game_date,
            sg.home_team_id,
            sg.away_team_id,
            ht.name as home_team,
            at.name as away_team
        FROM scheduled_games sg
        LEFT JOIN team ht ON sg.home_team_id = ht.team_id
        LEFT JOIN team at ON sg.away_team_id = at.team_id
        WHERE sg.game_date >= ? AND sg.game_date <= ?
          AND sg.game_id NOT IN (SELECT DISTINCT game_id FROM gamedata)
        ORDER BY sg.game_date ASC
        """,
        [season_dates["start_date"], season_dates["end_date"]],
    )

    # Compile games list
    games_list = []
    for row in upcoming.rows:
        games_list.append(
            {
                "game_id": row["game_id"],
                "game_date": row["game_date"],
                "home_team_id": row["home_team_id"],
                "away_team_id": row["away_team_id"],
                "home_team": row["home_team"],
                "away_team": row["away_team"],
                "home_team_score": None,
                "away_team_score": None,
                "game_status": "Upcoming",
                "game_type": "upcoming",
            }
        )

    for row in completed.rows:
        games_list.append(
            {
                "game_id": row["game_id"],
                "game_date": row["game_date"],
                "home_team_id": row["home_team_id"],
                "away_team_id": row["away_team_id"],
                "home_team": row["home_team"],
                "away_team": row["away_team"],
                "home_team_score": row["home_team_score"],
                "away_team_score": row["away_team_score"],
                "game_status": row["game_status"],
                "game_type": row["game_type"],
            }
        )

    # Fetch teams active in this season
    teams_result = await db.execute(
        """
        SELECT DISTINCT t.team_id, t.name
        FROM team t
        WHERE t.team_id IN (
            SELECT DISTINCT home_team_id FROM gamedata WHERE season_id = ?
            UNION
            SELECT DISTINCT away_team_id FROM gamedata WHERE season_id = ?
            UNION
            SELECT DISTINCT home_team_id FROM scheduled_games sg
            WHERE sg.game_date >= ? AND sg.game_date <= ?
            UNION
            SELECT DISTINCT away_team_id FROM scheduled_games sg
            WHERE sg.game_date >= ? AND sg.game_date <= ?
        )
        ORDER BY t.name
        """,
        [
            season_id,
            season_id,
            season_dates["start_date"],
            season_dates["end_date"],
            season_dates["start_date"],
            season_dates["end_date"],
        ],
    )

    teams = [
        {"team_id": row["team_id"], "name": row["name"]} for row in teams_result.rows
    ]

    return Response.json(
        {
            "games": games_list,
            "teams": teams,
        }
    )


async def predict_run_view(request, datasette):
    """GET /predict/run - Run simulation and return results."""
    try:
        # Parse query parameters from URL
        query_string = request.scope.get("query_string", b"").decode("utf-8")
        params = urllib.parse.parse_qs(query_string)

        game_id_list = params.get("game_id", [])
        if not game_id_list:
            return Response.html("<p>Missing game_id</p>", status=400)

        game_id = int(game_id_list[0])
        n_sims = int(params.get("n_simulations", ["1000"])[0])
        decay_preset = params.get("decay", ["medium"])[0]
        lookback = int(params.get("lookback", ["20"])[0])
    except ValueError:
        return Response.html("<p>Invalid parameters</p>", status=400)
    # Same choices as the form; clamp instead of erroring on hand-edited URLs
    if n_sims not in (100, 1000, 10000, 100000):
        n_sims = 1000
    lookback = min(max(lookback, 5), 82)

    # Map decay preset to rate
    decay_rates = {"slow": 0.05, "medium": 0.1, "fast": 0.25}
    decay_rate = decay_rates.get(decay_preset, 0.1)

    # Fetch game info - try gamedata first, then scheduled_games
    db = datasette.get_database("my_database")

    # Try to find in completed games
    game_result = await db.execute(
        "SELECT game_id, season_id, home_team_id, away_team_id, game_date FROM gamedata WHERE game_id = ?",
        [game_id],
    )

    game = None
    season_id = None

    if game_result.rows:
        game = game_result.rows[0]
        season_id = game["season_id"]
    else:
        # Try scheduled games
        scheduled = await db.execute(
            """
            SELECT sg.game_id, sg.home_team_id, sg.away_team_id, sg.game_date,
                   s.season_id
            FROM scheduled_games sg
            LEFT JOIN season s ON (
                sg.game_date >= s.start_date AND
                sg.game_date <= s.end_date AND
                s.career = 1 AND s.playoff = 0
            )
            WHERE sg.game_id = ?
            """,
            [game_id],
        )
        if scheduled.rows:
            game = scheduled.rows[0]
            season_id = game["season_id"]

    if not game:
        return Response.html("<p>Game not found</p>", status=404)
    home_team_id = game["home_team_id"]
    away_team_id = game["away_team_id"]
    game_date = game["game_date"]

    # Fetch team names
    team_names_result = await db.execute(
        "SELECT team_id, name FROM team WHERE team_id IN (?, ?)",
        [home_team_id, away_team_id],
    )
    team_names = {row["team_id"]: row["name"] for row in team_names_result.rows}
    home_team_name = team_names.get(home_team_id, "Unknown")
    away_team_name = team_names.get(away_team_id, "Unknown")

    # Fetch game details (scores and status if completed)
    game_details = None
    game_status = "Upcoming"
    home_score = None
    away_score = None
    gamedata = await db.execute(
        """
        SELECT game_status, home_team_score, away_team_score
        FROM gamedata WHERE game_id = ?
        """,
        [game_id],
    )
    if gamedata.rows:
        game_details = gamedata.rows[0]
        game_status = game_details["game_status"] or "Unknown"
        home_score = game_details["home_team_score"]
        away_score = game_details["away_team_score"]

    # Load team stats
    team_stats_result = await db.execute(
        """
        SELECT team_id, attack_rate, defense_rate, so_win_rate
        FROM mc_team_stats
        WHERE season_id = ? AND team_id IN (?, ?)
        """,
        [season_id, home_team_id, away_team_id],
    )

    team_stats = {row["team_id"]: row for row in team_stats_result.rows}

    if home_team_id not in team_stats or away_team_id not in team_stats:
        return Response.html(
            "<p>Team stats not available for this season. Run retraining.</p>",
            status=400,
        )

    home_ts = team_stats[home_team_id]
    away_ts = team_stats[away_team_id]

    # Load officials and compute bias
    officials_result = await db.execute(
        """
        SELECT DISTINCT go.person_id, mos.home_win_pct
        FROM gameofficial go
        LEFT JOIN mc_official_stats mos ON go.person_id = mos.person_id
        WHERE go.game_id = ?
        """,
        [game_id],
    )

    official_biases = []
    for official in officials_result.rows:
        if official["home_win_pct"]:
            official_biases.append(official["home_win_pct"])

    official_bias = compute_official_bias(official_biases) if official_biases else 0.0

    # Build game parameters
    params_obj = GameParams(
        home_team_id=home_team_id,
        away_team_id=away_team_id,
        home_attack=home_ts["attack_rate"],
        home_defense=home_ts["defense_rate"],
        away_attack=away_ts["attack_rate"],
        away_defense=away_ts["defense_rate"],
        official_bias=official_bias,
        home_so_win_rate=home_ts["so_win_rate"],
        away_so_win_rate=away_ts["so_win_rate"],
    )

    config = SimConfig(
        n_simulations=n_sims, decay_rate=decay_rate, lookback_games=lookback
    )

    # Run simulation (CPU-bound; one at a time, off the event loop)
    async with _sim_lock:
        result = await asyncio.to_thread(run_simulation, params_obj, config)

    # Build goal differential chart data.
    # Positive diffs = home team wins; negative = away team wins.
    # Arranged left-to-right: home 5+ → home 1 | away 1 → away 5+
    DIFF_BUCKETS = [5, 4, 3, 2, 1, -1, -2, -3, -4, -5]
    diff_dist = result.goal_diff_distribution

    chart_labels = []
    chart_values = []
    chart_colors = []

    for d in DIFF_BUCKETS:
        if d > 0:
            label = f"{home_team_name} +{d}" if d < 5 else f"{home_team_name} 5+"
            color = "#0066cc"
        else:
            label = (
                f"{away_team_name} +{abs(d)}" if abs(d) < 5 else f"{away_team_name} 5+"
            )
            color = "#cc0000"
        chart_labels.append(label)
        chart_values.append(diff_dist.get(d, 0.0))
        chart_colors.append(color)

    chart_data_json = json.dumps(
        {
            "labels": chart_labels,
            "values": chart_values,
            "colors": chart_colors,
        }
    )

    # Format game info
    game_info_html = f"""
    <div class="game-info">
        <h4>Game Information</h4>
        <table class="results-table">
            <tr>
                <td><strong>Date</strong></td>
                <td>{game_date}</td>
            </tr>
            <tr>
                <td><strong>Status</strong></td>
                <td>{game_status}</td>
            </tr>
    """
    if home_score is not None and away_score is not None:
        game_info_html += f"""
            <tr>
                <td><strong>Final Score</strong></td>
                <td>{home_team_name} {home_score} - {away_score} {away_team_name}</td>
            </tr>
        """
    game_info_html += """
        </table>
    </div>
    """

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>Prediction Results</title>
        <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
        <style>
            body {{ font-family: system-ui, sans-serif; margin: 20px; background: #f5f5f5; }}
            .container {{ max-width: 900px; margin: 0 auto; }}
            .mc-results {{ background: #fff; padding: 20px; border-radius: 8px; border: 2px solid #0066cc; }}
            .mc-results h3 {{ color: #0066cc; margin-top: 0; }}
            .mc-results h4 {{ margin-top: 20px; color: #333; }}
            .game-info {{ background: #f0f7ff; padding: 15px; border-radius: 6px; margin: 20px 0; }}
            .game-info h4 {{ margin-top: 0; }}
            .results-grid {{ display: flex; gap: 30px; margin: 20px 0; align-items: start; }}
            .outcome-boxes {{ display: flex; gap: 15px; }}
            .outcome-box {{ padding: 15px 20px; border-radius: 6px; text-align: center; min-width: 140px; }}
            .outcome-box.home-win {{ background: #e6f3ff; border: 2px solid #0066cc; }}
            .outcome-box.away-win {{ background: #ffe6e6; border: 2px solid #cc0000; }}
            .outcome-label {{ font-size: 12px; color: #666; text-transform: uppercase; margin-bottom: 8px; }}
            .team-name {{ font-size: 14px; font-weight: 600; margin-bottom: 8px; }}
            .outcome-percent {{ font-size: 28px; font-weight: bold; color: #333; }}
            .results-table {{ border-collapse: collapse; }}
            .results-table td {{ padding: 10px 15px; border-bottom: 1px solid #eee; }}
            .results-table tr:nth-child(even) {{ background-color: #f9f9f9; }}
            #scoreChart {{ max-height: 300px; }}
            .back-link {{ margin: 20px 0; }}
            .back-link a {{ color: #0066cc; text-decoration: none; }}
            .back-link a:hover {{ text-decoration: underline; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="back-link">
                <a href="/predict">← Back to Predictor</a>
            </div>

            <div class="mc-results">
                <h3>Prediction Results</h3>

                {game_info_html}

                <div class="results-grid">
                    <div class="outcome-boxes">
                        <div class="outcome-box home-win">
                            <div class="outcome-label">Home Win</div>
                            <div class="team-name">{home_team_name}</div>
                            <div class="outcome-percent">{result.home_win_pct}%</div>
                        </div>
                        <div class="outcome-box away-win">
                            <div class="outcome-label">Away Win</div>
                            <div class="team-name">{away_team_name}</div>
                            <div class="outcome-percent">{result.away_win_pct}%</div>
                        </div>
                    </div>

                    <table class="results-table">
                        <tr>
                            <td><strong>Regulation</strong></td>
                            <td>{result.home_reg_win_pct + result.away_reg_win_pct}%</td>
                        </tr>
                        <tr>
                            <td><strong>Overtime</strong></td>
                            <td>{result.ot_pct}%</td>
                        </tr>
                        <tr>
                            <td><strong>Shootout</strong></td>
                            <td>{result.so_pct}%</td>
                        </tr>
                        <tr>
                            <td colspan="2">&nbsp;</td>
                        </tr>
                        <tr>
                            <td><strong>Avg Home Goals</strong></td>
                            <td>{result.avg_home_goals}</td>
                        </tr>
                        <tr>
                            <td><strong>Avg Away Goals</strong></td>
                            <td>{result.avg_away_goals}</td>
                        </tr>
                    </table>
                </div>

                <h4>Goal Differential Distribution</h4>
                <div style="position: relative; width: 100%; height: 320px; margin: 20px 0;">
                    <canvas id="scoreChart"></canvas>
                </div>

                <p><small>Simulations: {result.n_simulations} &mdash;
                Blue = {home_team_name} win &nbsp;|&nbsp; Red = {away_team_name} win &nbsp;|&nbsp;
                5+ includes all margins of 5 or more goals</small></p>
            </div>
        </div>

        <script>
            const chartData = {chart_data_json};
            const ctx = document.getElementById('scoreChart').getContext('2d');
            const chart = new Chart(ctx, {{
                type: 'bar',
                data: {{
                    labels: chartData.labels,
                    datasets: [{{
                        label: 'Probability (%)',
                        data: chartData.values,
                        backgroundColor: chartData.colors,
                        borderColor: chartData.colors.map(c => c === '#0066cc' ? '#0052a3' : '#aa0000'),
                        borderWidth: 1
                    }}]
                }},
                options: {{
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {{
                        legend: {{ display: false }},
                        title: {{ display: true, text: 'Goal Differential — Final Score Outcomes' }}
                    }},
                    scales: {{
                        x: {{
                            grid: {{ color: (ctx) => ctx.index === 4 ? '#999' : '#e0e0e0' }}
                        }},
                        y: {{ beginAtZero: true, title: {{ display: true, text: 'Probability (%)' }} }}
                    }}
                }}
            }});
        </script>
    </body>
    </html>
    """

    return Response.html(html)


# ponytail: in-process cache keyed by (season_id, today); one entry per real
# season, cleared on container restart (db-push restarts it).
_standings_cache: dict[int, tuple[str, str]] = {}


async def predict_standings_view(request, datasette):
    """GET /predict/standings - Simulate final division standings for a season.

    Thousands of simulations per request, so compute at most once per season
    per day, one at a time, off the event loop.
    """
    season_id = request.args.get("season_id", "90")
    season_id = int(season_id) if season_id.isdigit() and len(season_id) < 6 else 90
    today = datetime.now(UTC).date().isoformat()
    cached = _standings_cache.get(season_id)
    if not cached or cached[0] != today:
        async with _sim_lock:
            cached = _standings_cache.get(season_id)
            if not cached or cached[0] != today:
                response = await _predict_standings(request, datasette, season_id)
                if response.status != 200:
                    return response
                cached = (today, response.body)
                _standings_cache[season_id] = cached
    return Response.html(cached[1], headers=CACHE_HEADERS)


async def _predict_standings(request, datasette, season_id):
    db = datasette.get_database("my_database")

    # Fetch all regular seasons for the selector
    seasons_result = await db.execute(
        """
        SELECT season_id, season_name FROM season
        WHERE career = 1 AND playoff = 0
        ORDER BY season_id DESC
        """
    )
    seasons = seasons_result.rows

    # Fetch season date range
    season_info = await db.execute(
        "SELECT start_date, end_date, season_name FROM season WHERE season_id = ?",
        [season_id],
    )
    if not season_info.rows:
        return Response.html("<p>Season not found</p>", status=404)
    season_dates = season_info.rows[0]
    season_name = season_dates["season_name"]

    # Check that division data exists for this season
    div_check = await db.execute(
        "SELECT COUNT(*) as cnt FROM team_season_division WHERE season_id = ?",
        [season_id],
    )
    if not div_check.rows or div_check.rows[0]["cnt"] == 0:
        html = await datasette.render_template(
            "season_predictor.html",
            {
                "seasons": seasons,
                "season_id": season_id,
                "season_name": season_name,
                "error": f"No division data for season {season_id}. Run: just divisions {season_id}",
                "divisions": [],
                "remaining_games": 0,
                "n_simulations": 0,
            },
            request=request,
        )
        return Response.html(html)

    # Compute current standings from completed games
    standings_result = await db.execute(
        """
        SELECT
            t.team_id,
            t.name,
            COUNT(*) as gp,
            SUM(CASE
                WHEN (g.home_team_id = t.team_id AND g.home_team_score > g.away_team_score)
                  OR (g.away_team_id = t.team_id AND g.away_team_score > g.home_team_score)
                THEN 1 ELSE 0 END) as wins,
            SUM(CASE
                WHEN g.game_status = 'Final'
                 AND ((g.home_team_id = t.team_id AND g.home_team_score < g.away_team_score)
                   OR (g.away_team_id = t.team_id AND g.away_team_score < g.home_team_score))
                THEN 1 ELSE 0 END) as losses,
            SUM(CASE
                WHEN g.game_status != 'Final'
                 AND ((g.home_team_id = t.team_id AND g.home_team_score < g.away_team_score)
                   OR (g.away_team_id = t.team_id AND g.away_team_score < g.home_team_score))
                THEN 1 ELSE 0 END) as otl,
            SUM(CASE
                WHEN (g.home_team_id = t.team_id AND g.home_team_score > g.away_team_score)
                  OR (g.away_team_id = t.team_id AND g.away_team_score > g.home_team_score)
                THEN 2
                WHEN g.game_status != 'Final'
                 AND ((g.home_team_id = t.team_id AND g.home_team_score < g.away_team_score)
                   OR (g.away_team_id = t.team_id AND g.away_team_score < g.home_team_score))
                THEN 1
                ELSE 0 END) as points,
            SUM(CASE
                WHEN g.game_status = 'Final'
                 AND ((g.home_team_id = t.team_id AND g.home_team_score > g.away_team_score)
                   OR (g.away_team_id = t.team_id AND g.away_team_score > g.home_team_score))
                THEN 1 ELSE 0 END) as reg_wins,
            SUM(CASE
                WHEN g.game_status != 'Final SO'
                 AND ((g.home_team_id = t.team_id AND g.home_team_score > g.away_team_score)
                   OR (g.away_team_id = t.team_id AND g.away_team_score > g.home_team_score))
                THEN 1 ELSE 0 END) as row_wins
        FROM team t
        JOIN gamedata g ON (g.home_team_id = t.team_id OR g.away_team_id = t.team_id)
        WHERE g.season_id = ?
        GROUP BY t.team_id, t.name
        """,
        [season_id],
    )
    current_standings = {row["team_id"]: dict(row) for row in standings_result.rows}

    # Fetch remaining (unplayed) games for this season
    remaining_result = await db.execute(
        """
        SELECT sg.game_id, sg.home_team_id, sg.away_team_id
        FROM scheduled_games sg
        WHERE sg.game_date >= ? AND sg.game_date <= ?
          AND sg.game_id NOT IN (SELECT DISTINCT game_id FROM gamedata)
        """,
        [season_dates["start_date"], season_dates["end_date"]],
    )
    remaining_games = remaining_result.rows

    # Load mc_team_stats for this season
    stats_result = await db.execute(
        "SELECT team_id, attack_rate, defense_rate, so_win_rate FROM mc_team_stats WHERE season_id = ?",
        [season_id],
    )
    team_stats = {row["team_id"]: row for row in stats_result.rows}

    # Run Monte Carlo simulation across all remaining games (vectorized)
    # Tracks points, reg wins, ROW, and total wins per trial for tiebreaking.
    N = 1000
    rng = np.random.default_rng()
    config = SimConfig(n_simulations=N, decay_rate=0.1, lookback_games=20)

    def _zeros() -> np.ndarray:
        return np.zeros(N, dtype=np.float32)

    sim_points: dict[int, np.ndarray] = {tid: _zeros() for tid in current_standings}
    sim_reg_wins: dict[int, np.ndarray] = {tid: _zeros() for tid in current_standings}
    sim_row: dict[int, np.ndarray] = {tid: _zeros() for tid in current_standings}
    sim_wins: dict[int, np.ndarray] = {tid: _zeros() for tid in current_standings}

    def _simulate_remaining():
        for game in remaining_games:
            _simulate_game(game)

    def _simulate_game(game):
        home_id = game["home_team_id"]
        away_id = game["away_team_id"]
        if home_id not in team_stats or away_id not in team_stats:
            return

        ht = team_stats[home_id]
        at = team_stats[away_id]

        game_params = GameParams(
            home_team_id=home_id,
            away_team_id=away_id,
            home_attack=ht["attack_rate"],
            home_defense=ht["defense_rate"],
            away_attack=at["attack_rate"],
            away_defense=at["defense_rate"],
            home_so_win_rate=ht["so_win_rate"],
            away_so_win_rate=at["so_win_rate"],
        )

        result = run_simulation(game_params, config)

        # Regulation outcomes
        home_reg_p = result.home_reg_win_pct / 100.0
        away_reg_p = result.away_reg_win_pct / 100.0
        ot_p = result.ot_pct / 100.0
        so_p = result.so_pct / 100.0
        ot_frac = ot_p / (ot_p + so_p) if (ot_p + so_p) > 0 else 0.5

        rand1 = rng.random(N)
        home_reg_win = rand1 < home_reg_p
        away_reg_win = rand1 > (1.0 - away_reg_p)
        goes_extra = ~home_reg_win & ~away_reg_win

        # Split extra time into OT vs SO
        is_ot = goes_extra & (rng.random(N) < ot_frac)
        is_so = goes_extra & ~is_ot

        # OT winner: home has HOME_OT_WIN_PCT advantage
        ot_rand = rng.random(N)
        ot_home_win = is_ot & (ot_rand < HOME_OT_WIN_PCT)
        ot_away_win = is_ot & ~ot_home_win

        # SO winner: use team-specific SO win rate
        so_home_win = is_so & (rng.random(N) < ht["so_win_rate"])
        so_away_win = is_so & ~so_home_win

        # Derived outcomes
        home_any_win = home_reg_win | ot_home_win | so_home_win
        away_any_win = away_reg_win | ot_away_win | so_away_win
        home_row_win = home_reg_win | ot_home_win  # tiebreaker (b): reg + OT, not SO
        away_row_win = away_reg_win | ot_away_win

        if home_id in sim_points:
            sim_points[home_id] += np.where(
                home_any_win, 2, np.where(away_any_win, 1, 0)
            )
            sim_reg_wins[home_id] += home_reg_win.astype(np.float32)
            sim_row[home_id] += home_row_win.astype(np.float32)
            sim_wins[home_id] += home_any_win.astype(np.float32)
        if away_id in sim_points:
            sim_points[away_id] += np.where(
                away_any_win, 2, np.where(home_any_win, 1, 0)
            )
            sim_reg_wins[away_id] += away_reg_win.astype(np.float32)
            sim_row[away_id] += away_row_win.astype(np.float32)
            sim_wins[away_id] += away_any_win.astype(np.float32)

    await asyncio.to_thread(_simulate_remaining)

    # Fetch division and conference assignments for this season
    div_result = await db.execute(
        """
        SELECT tsd.team_id, tsd.division_name, tsd.conference_name
        FROM team_season_division tsd
        WHERE tsd.season_id = ?
        """,
        [season_id],
    )
    team_div_map = {
        row["team_id"]: {
            "division": row["division_name"],
            "conference": row["conference_name"],
        }
        for row in div_result.rows
    }

    def _current_sort_key(t: dict) -> tuple:
        return (t["points"], t["reg_wins"], t["row_wins"], t["wins"])

    def _predicted_sort_key(t: dict) -> tuple:
        return (
            t["predicted_pts"],
            t["predicted_reg_wins"],
            t["predicted_row"],
            t["predicted_wins"],
        )

    # Build nested structure: conference → division → [teams]
    conference_data: dict[str, dict[str, list[dict]]] = {}
    zeros = np.zeros(N)

    for team_id, standing in current_standings.items():
        mapping = team_div_map.get(team_id)
        if not mapping:
            continue

        conf_name = mapping["conference"]
        div_name = mapping["division"]
        current_pts = standing["points"]

        final_pts = current_pts + sim_points.get(team_id, zeros)
        final_reg = standing["reg_wins"] + sim_reg_wins.get(team_id, zeros)
        final_row = standing["row_wins"] + sim_row.get(team_id, zeros)
        final_wins = standing["wins"] + sim_wins.get(team_id, zeros)

        conference_data.setdefault(conf_name, {}).setdefault(div_name, []).append(
            {
                "team_id": team_id,
                "name": standing["name"],
                "gp": standing["gp"],
                "wins": standing["wins"],
                "losses": standing["losses"],
                "otl": standing["otl"],
                "reg_wins": standing["reg_wins"],
                "row_wins": standing["row_wins"],
                "points": current_pts,
                "predicted_pts": int(np.median(final_pts)),
                "predicted_reg_wins": int(np.median(final_reg)),
                "predicted_row": int(np.median(final_row)),
                "predicted_wins": int(np.median(final_wins)),
                "p10": int(np.percentile(final_pts, 10)),
                "p90": int(np.percentile(final_pts, 90)),
            }
        )

    # Sort each division; assign current and predicted ranks
    for divisions in conference_data.values():
        for teams in divisions.values():
            teams.sort(key=_current_sort_key, reverse=True)
            for i, team in enumerate(teams):
                team["current_rank"] = i + 1

            predicted_order = sorted(teams, key=_predicted_sort_key, reverse=True)
            rank_map = {t["team_id"]: i + 1 for i, t in enumerate(predicted_order)}
            for team in teams:
                team["predicted_rank"] = rank_map[team["team_id"]]
                team["rank_change"] = team["current_rank"] - team["predicted_rank"]

    # Convert to sorted list for the template: [(conf, [(div, teams), ...]), ...]
    conferences = [
        (conf, sorted(divs.items())) for conf, divs in sorted(conference_data.items())
    ]

    html = await datasette.render_template(
        "season_predictor.html",
        {
            "seasons": seasons,
            "season_id": season_id,
            "season_name": season_name,
            "conferences": conferences,
            "remaining_games": len(remaining_games),
            "n_simulations": N,
            "error": None,
        },
        request=request,
    )
    return Response.html(html)
