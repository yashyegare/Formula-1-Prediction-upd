"""Prediction scoring — deliberately free of Flask.

The API (predictions_api) and the post-race sync job (sync_season_db, run
from the scheduled refresh workflow without the web stack installed) both
score predictions. Keeping the math here means the sync job imports only
the database layer, not flask / flask_login.
"""

from database import _fetchall, _is_pg, get_connection

# Same scale race_intelligence.py uses to publish expected_points; keeping the
# two in sync is what makes the reconcile endpoint's columns comparable.
RACE_POINTS = (25, 18, 15, 12, 10, 8, 6, 4, 2, 1)


def points_for_position(pos) -> int:
    if isinstance(pos, bool) or not isinstance(pos, int):
        return 0
    return RACE_POINTS[pos - 1] if 1 <= pos <= len(RACE_POINTS) else 0


def load_real_results(season: int) -> dict:
    """{race_id: {driver_id: position}} for every scored round of a season."""
    with get_connection() as conn:
        result_rows = _fetchall(
            conn,
            "SELECT round_num, driver_id, position FROM results "
            "WHERE year = " + ("%s" if _is_pg() else "?")
            + " ORDER BY round_num, position",
            (season,),
        )

    real_results: dict[str, dict[str, int]] = {}
    for r in result_rows:
        race_id = f"{season}_r{r['round_num']}"
        real_results.setdefault(race_id, {})[r["driver_id"]] = r["position"]

    return real_results


def score_grids(grids: dict, real_results: dict) -> dict:
    """Pure scoring of predicted grids against known results.

    Each driver placed in a raced round earns 10 points minus how many
    places they were off (floored at 0).
    """
    if not isinstance(grids, dict):
        grids = {}
    total_score = 0
    total_max = 0
    exact_matches = 0
    total_positions = 0
    breakdown = []

    for race_id, predicted_grid in grids.items():
        if not isinstance(predicted_grid, list):
            continue

        real_grid = real_results.get(race_id)
        if not real_grid:
            continue  # No real results yet for this race

        race_score = 0
        race_max = 0

        for pos_idx, driver_id in enumerate(predicted_grid):
            if not driver_id:
                continue
            predicted_pos = pos_idx + 1
            actual_pos = real_grid.get(driver_id)
            if actual_pos is None:
                continue  # Driver didn't race this round

            race_max += 10
            position_diff = abs(predicted_pos - actual_pos)
            points = max(0, 10 - position_diff)
            race_score += points
            total_positions += position_diff

            if predicted_pos == actual_pos:
                exact_matches += 1

        total_score += race_score
        total_max += race_max

        breakdown.append({
            "race": race_id,
            "score": race_score,
            "max": race_max,
        })

    accuracy = (total_score / total_max * 100) if total_max > 0 else 0

    return {
        "accuracyScore": round(accuracy, 2),
        "racesScored": len(breakdown),
        "exactMatches": exact_matches,
        "totalPositions": total_positions,
        "raceBreakdown": breakdown,
    }


def score_prediction(grids: dict, season: int) -> dict:
    """
    Score a prediction against real race results.

    Args:
        grids: dict of {race_id: [driver_id_p1, driver_id_p2, ...]}
        season: the season year

    Returns:
        {
            "accuracyScore": float (0-100),
            "racesScored": int,
            "exactMatches": int,
            "totalPositions": int,
            "raceBreakdown": [{"race": str, "score": int, "max": int}, ...]
        }
    """
    return score_grids(grids, load_real_results(season))
