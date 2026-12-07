"""Datasette plugin for displaying AHL playoff bracket predictions."""

import json
from datetime import date

from datasette import hookimpl
from datasette.database import QueryInterrupted
from datasette.utils.asgi import Response

# Data changes once a day; let Traefik/Cloudflare absorb repeat hits.
# Datasette swaps this for "private, no-store" on requests with cookies.
CACHE_HEADERS = {"Cache-Control": "public, max-age=3600"}


def _json(data, status=200):
    headers = CACHE_HEADERS if status == 200 else {"Cache-Control": "no-store"}
    return Response.json(data, status=status, headers=headers)


def _parse_date(value):
    """Return value if it is a YYYY-MM-DD date, else None."""
    if not value or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


async def _latest_playoff_season_id(db):
    """Latest playoff season - prefer actual playoffs over projections (999)."""
    result = await db.execute(
        """
        SELECT playoff_season_id
        FROM playoff_brackets
        ORDER BY
          CASE WHEN playoff_season_id = 999 THEN 1 ELSE 0 END ASC,
          playoff_season_id DESC
        LIMIT 1
        """
    )
    return result.rows[0][0] if result.rows else 999


async def _team_names(db):
    result = await db.execute("SELECT team_id, name FROM team")
    return {row["team_id"]: row["name"] for row in result.rows}


@hookimpl
def menu_links(datasette, actor):
    """Add playoff bracket link to menu."""
    return [
        {"href": "/playoffs", "label": "Playoff Bracket"},
    ]


@hookimpl
def register_routes():
    """Register playoff bracket routes."""
    return [
        (r"^/playoffs$", playoffs_view),
        (r"^/playoffs/data$", playoffs_data_api),
        (r"^/playoffs/dates$", playoffs_dates_api),
    ]


async def playoffs_view(request, datasette):
    """Render main playoff bracket page using template."""
    return Response.html(
        await datasette.render_template("playoffs.html", {}, request=request),
        headers=CACHE_HEADERS,
    )


async def playoffs_data_api(request, datasette):
    """API endpoint returning playoff bracket data as JSON.

    Returns the most recent playoff bracket with full bracket projection filled in.
    Prioritizes actual playoffs over projections. Projections use playoff_season_id=999.
    Supports ?date=YYYY-MM-DD to get historical snapshots.
    """
    db = datasette.get_database()
    try:
        # ?date=YYYY-MM-DD selects a historical snapshot; anything else = latest
        requested_date = _parse_date(request.args.get("date"))
        playoff_season_id = await _latest_playoff_season_id(db)
        names = await _team_names(db)

        # Check if we should load from snapshot
        use_snapshot = False
        champion_probs = {}
        snapshot_bracket = []
        if requested_date:
            snapshot = await db.execute(
                "SELECT bracket_json, champion_probs_json FROM playoff_prediction_snapshots WHERE playoff_season_id = ? AND snapshot_date = ? LIMIT 1",
                [playoff_season_id, requested_date],
            )
            if snapshot.rows:
                use_snapshot = True
                snapshot_bracket = json.loads(snapshot.rows[0][0])
                champion_probs = json.loads(snapshot.rows[0][1])

        is_projected = playoff_season_id == 999

        # If loading from snapshot, build response from snapshot data
        if use_snapshot:
            # Build series list from snapshot bracket data
            series_list = []
            team_names = {}

            # Convert snapshot data back to series format
            for bracket_item in snapshot_bracket:
                series_id = bracket_item.get("series_id")

                for key in ("higher_id", "lower_id"):
                    team_id = bracket_item.get(key)
                    if team_id:
                        team_names[team_id] = names.get(team_id, f"Team {team_id}")

                # Get prediction for this series if available
                prediction = None
                if bracket_item.get("higher_pct") is not None:
                    # Probabilities in snapshot are stored as percentages (0-100)
                    prediction = {
                        "home_series_win_pct": bracket_item.get("higher_pct", 50),
                        "away_series_win_pct": bracket_item.get("lower_pct", 50),
                        "expected_games": bracket_item.get("expected_games"),
                        "games_dist": bracket_item.get("games_dist"),
                    }

                # Determine max games
                round_num = bracket_item.get("round", 1)
                if round_num == 1:
                    max_games = 3
                elif round_num in (2, 3):
                    max_games = 5
                else:
                    max_games = 7

                series_list.append(
                    {
                        "series_id": series_id,
                        "round_number": bracket_item.get("round"),
                        "series_label": bracket_item.get("label"),
                        "higher_seed_team_id": bracket_item.get("higher_id"),
                        "lower_seed_team_id": bracket_item.get("lower_id"),
                        "prediction": prediction,
                        "max_games": max_games,
                        "is_tbd": False,
                    }
                )

            return _json(
                {
                    "series": series_list,
                    "team_names": team_names,
                    "champion_probs": champion_probs,
                    "is_projected": is_projected,
                    "playoff_season_id": playoff_season_id,
                    "snapshot_date": requested_date,
                }
            )

        # Get all bracket series (current data, not snapshot)
        all_series_result = await db.execute(
            """
            SELECT
                pb.series_id,
                pb.round_number,
                pb.series_label,
                pb.higher_seed_team_id,
                pb.lower_seed_team_id,
                t1.name as higher_team_name,
                t2.name as lower_team_name
            FROM playoff_brackets pb
            LEFT JOIN team t1 ON pb.higher_seed_team_id = t1.team_id
            LEFT JOIN team t2 ON pb.lower_seed_team_id = t2.team_id
            WHERE pb.playoff_season_id = ?
            ORDER BY pb.round_number, pb.series_label
            """,
            [playoff_season_id],
        )

        all_series = all_series_result.rows
        series_list = []
        team_names = {}

        # Build maps for quick lookup
        series_by_id = {}  # series_id -> row
        series_predictions = {}  # series_id -> prediction
        expected_winners = {}  # series_id -> team_id
        eliminated_teams = set()  # teams that have been eliminated

        for row in all_series:
            series_by_id[row["series_id"]] = row
            higher_team_id = row["higher_seed_team_id"]
            lower_team_id = row["lower_seed_team_id"]

            # Check if this series is actually complete using actual game results
            if higher_team_id and lower_team_id:
                # Count actual wins between these two teams in playoff games
                # Playoff seasons are those >= 80 and distinct from regular seasons
                lookup = await db.execute(
                    """
                    SELECT
                        SUM(CASE WHEN home_team_id = ? AND home_team_score > away_team_score THEN 1 ELSE 0 END) +
                        SUM(CASE WHEN away_team_id = ? AND away_team_score > home_team_score THEN 1 ELSE 0 END) as wins_a,
                        SUM(CASE WHEN home_team_id = ? AND home_team_score > away_team_score THEN 1 ELSE 0 END) +
                        SUM(CASE WHEN away_team_id = ? AND away_team_score > home_team_score THEN 1 ELSE 0 END) as wins_b
                    FROM gamedata
                    WHERE season_id >= 80
                      AND ((home_team_id = ? AND away_team_id = ?) OR (home_team_id = ? AND away_team_id = ?))
                    """,
                    [
                        higher_team_id,
                        higher_team_id,
                        lower_team_id,
                        lower_team_id,
                        higher_team_id,
                        lower_team_id,
                        lower_team_id,
                        higher_team_id,
                    ],
                )
                result = lookup.rows[0] if lookup.rows else None
                if result and (
                    result[0] or result[1]
                ):  # If there are any games between these teams
                    wins_a = result[0] or 0
                    wins_b = result[1] or 0

                    # Series is complete if one team has majority wins (2 out of 3, 3 out of 5, or 4 out of 7)
                    # For AHL best-of series, first to 2, 3, or 4 wins
                    if wins_a >= 2 and wins_a > wins_b:  # Higher seed won series
                        eliminated_teams.add(lower_team_id)
                        expected_winners[row["series_id"]] = higher_team_id
                    elif wins_b >= 2 and wins_b > wins_a:  # Lower seed won series
                        eliminated_teams.add(higher_team_id)
                        expected_winners[row["series_id"]] = lower_team_id

            # Get latest prediction for this series
            lookup = await db.execute(
                """
                SELECT home_series_win_pct, away_series_win_pct, expected_games, games_dist_json
                FROM playoff_series_predictions
                WHERE series_id = ?
                ORDER BY snapshot_date DESC
                LIMIT 1
                """,
                [row["series_id"]],
            )
            pred_row = lookup.rows[0] if lookup.rows else None
            if pred_row:
                series_predictions[row["series_id"]] = {
                    "home_series_win_pct": pred_row[0],
                    "away_series_win_pct": pred_row[1],
                    "expected_games": pred_row[2],
                    "games_dist": pred_row[3],  # JSON string
                }

                # Determine expected winner and track eliminations
                # A team is eliminated if opponent has >99% win probability (only for incomplete series)
                # or if they've actually lost their series (checked above with actual game results)
                if (
                    row["series_id"] not in expected_winners
                ):  # Only if not already determined by actual result
                    home_prob = pred_row[0]
                    away_prob = pred_row[1]

                    if row["higher_seed_team_id"] and row["lower_seed_team_id"]:
                        if home_prob > 50:
                            expected_winners[row["series_id"]] = row[
                                "higher_seed_team_id"
                            ]
                            if away_prob < 1:  # Lower seed effectively eliminated
                                eliminated_teams.add(row["lower_seed_team_id"])
                        else:
                            expected_winners[row["series_id"]] = row[
                                "lower_seed_team_id"
                            ]
                            if home_prob < 1:  # Higher seed effectively eliminated
                                eliminated_teams.add(row["higher_seed_team_id"])
                    elif row["higher_seed_team_id"]:
                        expected_winners[row["series_id"]] = row["higher_seed_team_id"]
                    elif row["lower_seed_team_id"]:
                        expected_winners[row["series_id"]] = row["lower_seed_team_id"]

        # Get series relationship information to fill TBD slots
        lookup = await db.execute(
            """
            SELECT series_id, source_series_a_id, source_series_b_id
            FROM playoff_brackets
            WHERE playoff_season_id = ?
            """,
            [playoff_season_id],
        )
        series_sources = {}  # series_id -> (source_a_id, source_b_id)
        for series_id, source_a, source_b in lookup.rows:
            series_sources[series_id] = (source_a, source_b)

        # Build series list with TBD slots filled with expected winners
        for row in all_series:
            series_id = row["series_id"]
            source_a, source_b = series_sources.get(series_id, (None, None))

            # Determine actual teams to display
            higher_team_id = row["higher_seed_team_id"]
            lower_team_id = row["lower_seed_team_id"]
            higher_team_name = row["higher_team_name"]
            lower_team_name = row["lower_team_name"]

            # Fill TBD slots with expected winners from source series
            # But only if the team hasn't been eliminated
            if not higher_team_id and source_a and source_a in expected_winners:
                candidate = expected_winners[source_a]
                if candidate not in eliminated_teams:
                    higher_team_id = candidate
                    higher_team_name = names.get(
                        higher_team_id, f"Team {higher_team_id}"
                    )

            if not lower_team_id and source_b and source_b in expected_winners:
                candidate = expected_winners[source_b]
                if candidate not in eliminated_teams:
                    lower_team_id = candidate
                    lower_team_name = names.get(lower_team_id, f"Team {lower_team_id}")

            # Determine max games for this series based on round
            round_num = row["round_number"]
            if round_num == 1:
                max_games = 3
            elif round_num in (2, 3):
                max_games = 5
            else:  # Conference finals and beyond
                max_games = 7

            prediction = series_predictions.get(series_id)

            series_list.append(
                {
                    "series_id": series_id,
                    "round_number": row["round_number"],
                    "series_label": row["series_label"],
                    "higher_seed_team_id": higher_team_id,
                    "lower_seed_team_id": lower_team_id,
                    "prediction": prediction,
                    "max_games": max_games,
                    "is_tbd": not (
                        row["higher_seed_team_id"] or row["lower_seed_team_id"]
                    ),
                }
            )

            # Track team names
            if higher_team_id:
                team_names[higher_team_id] = higher_team_name
            if lower_team_id:
                team_names[lower_team_id] = lower_team_name

        # Compute champion probabilities by tracing each team's bracket path
        # Only show if all 23 playoff teams can be calculated; otherwise show nothing
        # (6 Atlantic + 5 Central + 5 North + 7 Pacific = 23 teams)
        champion_probs = {}

        # Load all series into memory for fast lookups
        lookup = await db.execute(
            """
            SELECT pb.series_id, pb.round_number, pb.series_label, pb.higher_seed_team_id, pb.lower_seed_team_id,
                   pb.source_series_a_id, pb.source_series_b_id,
                   psp.home_series_win_pct, psp.away_series_win_pct
            FROM playoff_brackets pb
            LEFT JOIN playoff_series_predictions psp ON pb.series_id = psp.series_id
            WHERE pb.playoff_season_id = ?
            ORDER BY pb.round_number
            """,
            [playoff_season_id],
        )

        series_by_id = {}
        series_by_round = {}  # round -> list of series

        for row in lookup.rows:
            series_id = row["series_id"]
            series_by_id[series_id] = {
                "round": row["round_number"],
                "label": row["series_label"],
                "higher_id": row["higher_seed_team_id"],
                "lower_id": row["lower_seed_team_id"],
                "source_a": row["source_series_a_id"],
                "source_b": row["source_series_b_id"],
                "higher_prob": (row["home_series_win_pct"] or 50.0) / 100.0,
                "lower_prob": (row["away_series_win_pct"] or 50.0) / 100.0,
            }
            if row["round_number"] not in series_by_round:
                series_by_round[row["round_number"]] = []
            series_by_round[row["round_number"]].append(series_id)

        # Get all playoff teams (from R1)
        all_teams = set()
        for series_id in series_by_round.get(1, []):
            series = series_by_id[series_id]
            if series["higher_id"]:
                all_teams.add(series["higher_id"])
            if series["lower_id"]:
                all_teams.add(series["lower_id"])

        # Also add R2 bye teams (those not in R1)
        for series_id in series_by_round.get(2, []):
            series = series_by_id[series_id]
            if series["higher_id"]:
                all_teams.add(series["higher_id"])
            if series["lower_id"]:
                all_teams.add(series["lower_id"])

        # Helper: find which series a team plays in during a given round
        def find_team_series_in_round(team_id, round_num):
            """Find the series_id where team_id plays in round_num."""
            for series_id in series_by_round.get(round_num, []):
                series = series_by_id[series_id]
                if team_id == series["higher_id"] or team_id == series["lower_id"]:
                    return series_id

            return None

        # Trace championship path for each team
        for team_id in sorted(all_teams):
            # Skip teams that have been eliminated
            if team_id in eliminated_teams:
                continue

            prob = 1.0

            # Find starting round (R1 or R2 if bye)
            current_round = 1
            if not find_team_series_in_round(team_id, 1):
                current_round = 2

            # Trace through each round from current_round to Cup Final
            for round_num in range(current_round, 6):
                series_id = find_team_series_in_round(team_id, round_num)
                if not series_id:
                    prob = None
                    break

                series = series_by_id[series_id]

                # Multiply by win probability based on seed
                if team_id == series["higher_id"]:
                    prob *= series["higher_prob"]
                elif team_id == series["lower_id"]:
                    prob *= series["lower_prob"]
                else:
                    # Team should be in this series
                    prob = None
                    break

            if prob is not None and prob > 0:
                champion_probs[team_id] = prob

        # Only display if we have all 23 playoff teams
        if len(champion_probs) != 23:
            champion_probs = {}

        return _json(
            {
                "series": series_list,
                "team_names": team_names,
                "champion_probs": champion_probs,
                "is_projected": is_projected,
                "playoff_season_id": playoff_season_id,
            }
        )

    except QueryInterrupted:
        return _json({"error": "Query took too long"}, status=503)


async def playoffs_dates_api(request, datasette):
    """API endpoint returning available snapshot dates for historical comparison."""
    db = datasette.get_database()
    try:
        playoff_season_id = await _latest_playoff_season_id(db)
        result = await db.execute(
            """
            SELECT snapshot_date, snapshot_type, n_simulations, computed_at
            FROM playoff_prediction_snapshots
            WHERE playoff_season_id = ?
            ORDER BY snapshot_date DESC
            """,
            [playoff_season_id],
        )
    except QueryInterrupted:
        return _json({"error": "Query took too long"}, status=503)

    dates = [
        {
            "date": row["snapshot_date"],
            "type": row["snapshot_type"],
            "simulations": row["n_simulations"],
            "computed_at": row["computed_at"],
        }
        for row in result.rows
    ]
    return _json({"dates": dates, "playoff_season_id": playoff_season_id})
