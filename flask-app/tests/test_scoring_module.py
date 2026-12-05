"""scoring.py: pure scoring math, and importable without the web stack."""
import os
import subprocess
import sys

from scoring import points_for_position, score_grids


def test_exact_and_near_predictions_score_by_distance():
    real = {"2026_r1": {"ver": 1, "nor": 2, "lec": 3}}
    result = score_grids({"2026_r1": ["ver", "lec", "nor"]}, real)
    # ver exact (10), lec off by 1 (9), nor off by 1 (9)
    assert result["accuracyScore"] == round(28 / 30 * 100, 2)
    assert result["exactMatches"] == 1
    assert result["totalPositions"] == 2
    assert result["racesScored"] == 1


def test_unraced_rounds_and_absent_drivers_are_skipped():
    real = {"2026_r1": {"ver": 1}}
    result = score_grids({"2026_r1": ["ver", "ghost"], "2026_r9": ["ver"]}, real)
    assert result["racesScored"] == 1
    assert result["accuracyScore"] == 100.0


def test_malformed_grids_score_zero_instead_of_crashing():
    assert score_grids(None, {})["racesScored"] == 0
    assert score_grids({"2026_r1": "not-a-list"}, {"2026_r1": {"ver": 1}})["racesScored"] == 0


def test_points_scale_rejects_non_positions():
    assert points_for_position(1) == 25
    assert points_for_position(10) == 1
    assert points_for_position(11) == 0
    assert points_for_position(None) == 0
    assert points_for_position(True) == 0  # bool is an int subclass


def test_season_sync_imports_without_flask(tmp_path):
    """The scheduled refresh installs only the ML requirements; importing
    flask or flask_login from the sync path is what broke it."""
    code = (
        "import sys\n"
        "for m in ('flask', 'flask_login', 'flask_cors', 'flask_limiter'):\n"
        "    sys.modules[m] = None\n"
        "import scoring, sync_season_db\n"
        "print('ok')\n"
    )
    env = {**os.environ, "F1_DB_PATH": str(tmp_path / "sync.db")}
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = subprocess.run([sys.executable, "-c", code], cwd=here, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
