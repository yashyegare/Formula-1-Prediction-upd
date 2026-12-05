import json
import os
import hmac
import urllib.request

import joblib
import pandas as pd
from flask import Flask, jsonify, request
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from database import init_db, is_seeded, get_season_init_data, get_circuits as db_get_circuits, get_circuit_slugs, get_circuit_history
from auth import auth_bp, login_manager
from predictions_api import predictions_bp
from race_intelligence_api import race_intel_bp
import live_refresh
from extensions import limiter, register_limiter_error_handlers
from security import get_allowed_origins, get_secret_key, register_csrf_protection, register_security_headers

app = Flask(__name__)
app.secret_key = get_secret_key()

# Cloud Run / Render terminate TLS and proxy requests — trust one hop of X-Forwarded-*
# so rate limits key on the real client IP, not the proxy's IP.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# Rate limiting (in-memory storage; set RATELIMIT_STORAGE_URI when scaling out)
limiter.init_app(app)
# JSON bodies for all 429 responses (default is HTML, which breaks the frontends)
register_limiter_error_handlers(app)

# Cross-origin session cookies (Vercel frontend → hosted backend)
app.config["SESSION_COOKIE_SAMESITE"] = "None"
app.config["SESSION_COOKIE_SECURE"] = True
app.config["REMEMBER_COOKIE_SAMESITE"] = "None"
app.config["REMEMBER_COOKIE_SECURE"] = True

# Initialize Flask-Login
login_manager.init_app(app)

# Register blueprints
app.register_blueprint(auth_bp)
app.register_blueprint(predictions_bp)
app.register_blueprint(race_intel_bp)

# Initialize SQLite database on startup
init_db()
if not is_seeded():
    print("[WARN] Database is empty. Run 'python seed_data.py' to populate F1 season data.")

# In-memory cache for /api/init to avoid re-fetching from Jolpica on every request
_INIT_CACHE = {}
# CORS origins — allow localhost in dev, plus production frontends from env.
# Single source of truth shared with the CSRF Origin check (security.py).
# e.g. CORS_ORIGINS=https://your-app.vercel.app,https://simulator.vercel.app
# No route may opt out of this allowlist with its own @cross_origin(): a bare
# decorator reflects ANY origin (that shipped on /predictGrid and /roster once
# and silently bypassed this list).
CORS_ORIGINS = get_allowed_origins()

# Race-day live producer: an opt-in background thread that refreshes
# live_state.json (the /api/race-intel/live source) on a cadence.
# Off by default — only processes that set RACE_INTEL_LIVE_ENABLED=1
# spawn the thread (gunicorn multi-worker safety is in live_refresh).
live_refresh.start_background(app.logger)

CORS(app, resources={r"/*": {
    "origins": CORS_ORIGINS,
    "supports_credentials": True,
    "allow_headers": ["Content-Type", "Authorization"],
    "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
}})

# CSRF protection: verify Origin on state-changing requests that carry
# session credentials (see security.py for the rationale).
register_csrf_protection(app)

# Baseline security headers on every response (HSTS, nosniff, frame deny,
# referrer policy) — see security.py.
register_security_headers(app)

# Team colors for the 2026 grid (used by /api/init fallback)
TEAM_COLORS_2026 = {
    "mclaren": {"id": "mclaren", "name": "McLaren", "nationality": "British", "color": "#FF8000"},
    "ferrari": {"id": "ferrari", "name": "Ferrari", "nationality": "Italian", "color": "#D52E37"},
    "red_bull": {"id": "red_bull", "name": "Red Bull", "nationality": "Austrian", "color": "#4570C0"},
    "mercedes": {"id": "mercedes", "name": "Mercedes", "nationality": "German", "color": "#75F1D3"},
    "aston_martin": {"id": "aston_martin", "name": "Aston Martin", "nationality": "British", "color": "#229971"},
    "alpine": {"id": "alpine", "name": "Alpine F1 Team", "nationality": "French", "color": "#0093CC", "secondaryColor": "#FF87BC"},
    "audi": {"id": "audi", "name": "Audi", "nationality": "German", "color": "#BB0A30"},
    "rb": {"id": "rb", "name": "RB F1 Team", "nationality": "Italian", "color": "#6692FF"},
    "haas": {"id": "haas", "name": "Haas F1 Team", "nationality": "American", "color": "#B6BABD"},
    "williams": {"id": "williams", "name": "Williams", "nationality": "British", "color": "#64C4FF"},
    "cadillac": {"id": "cadillac", "name": "Cadillac F1 Team", "nationality": "American", "color": "#1E1E1E", "secondaryColor": "#E0E0E0"},
}

# Normalize Jolpica driver IDs to match the upstream frontend's expectations
DRIVER_ID_MAP = {
    "max_verstappen": "verstappen",
    "arvid_lindblad": "lindblad",
}

# Country code map for circuits
COUNTRY_CODES = {
    "australia": "au", "china": "cn", "japan": "jp", "bahrain": "bh",
    "saudi arabia": "sa", "usa": "us", "italy": "it", "monaco": "mc",
    "canada": "ca", "spain": "es", "austria": "at", "uk": "uk",
    "great britain": "uk", "hungary": "hu", "belgium": "be",
    "netherlands": "nl", "azerbaijan": "az", "singapore": "sg",
    "mexico": "mx", "brazil": "br", "qatar": "qa", "uae": "ae",
    "france": "fr", "portugal": "pt", "turkey": "tr", "malaysia": "my",
}


def _fetch_jolpica(url):
    """Fetch from Jolpica API with error handling."""
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def _live_standings(year):
    """Driver + constructor standings for the un-seeded-year fallback, read
    from Jolpica's own standings endpoint so the numbers are the season's
    real classification. (The old path returned a hardcoded 2026-R12
    snapshot for EVERY fallback year — wrong-season data on any un-seeded
    request.) Returns ([], []) if Jolpica has no standings yet."""
    def _parse(data, list_key, sub_key, id_key, out_key):
        entries = []
        lists = (data or {}).get("MRData", {}).get(
            "StandingsTable", {}).get("StandingsLists", [])
        for s in (lists[0].get(list_key, []) if lists else []):
            raw_id = s.get(sub_key, {}).get(id_key, "")
            try:
                pos = int(s.get("position"))
            except (TypeError, ValueError):
                continue
            if not raw_id or pos <= 0:
                continue
            try:
                pts = float(s.get("points", 0))
            except (TypeError, ValueError):
                pts = 0.0
            pts = int(pts) if pts == int(pts) else pts
            entries.append({
                "position": pos,
                out_key: DRIVER_ID_MAP.get(raw_id, raw_id),
                "points": pts,
            })
        return entries

    drivers = _parse(
        _fetch_jolpica(f"https://api.jolpi.ca/ergast/f1/{year}/driverStandings.json?limit=100"),
        "DriverStandings", "Driver", "driverId", "driverId")
    constructors = _parse(
        _fetch_jolpica(f"https://api.jolpi.ca/ergast/f1/{year}/constructorStandings.json?limit=100"),
        "ConstructorStandings", "Constructor", "constructorId", "teamId")
    return drivers, constructors


@app.route("/api/init", methods=["GET"])
def api_init():
    """Return season data in the format the upstream frontend expects:
    { schedule, teams, drivers, raceResults, driverStandings, constructorStandings }
    Served from SQLite — instant response, no external API calls.
    """
    year = request.args.get("year", 2026, type=int)

    # Try SQLite first (instant)
    data = get_season_init_data(year)
    if data is not None:
        return jsonify(data)

    # Fall back to live Jolpica fetch for un-seeded years (slow)
    cache_key = f"init_{year}"
    if cache_key in _INIT_CACHE:
        return jsonify(_INIT_CACHE[cache_key])

    base = f"https://api.jolpi.ca/ergast/f1/{year}"
    races_data = _fetch_jolpica(f"{base}.json?limit=100")
    drivers_data = _fetch_jolpica(f"{base}/drivers.json?limit=100")
    constructors_data = _fetch_jolpica(f"{base}/constructors.json?limit=100")

    # Bulk-fetch all season results with pagination (Jolpica caps pages at 100
    # result ROWS, so a race's Results block can straddle a page boundary —
    # merge by round rather than dedupe). This replaces the old per-round loop
    # (~24 sequential requests + sleeps ≈ 90s+), which could occupy both
    # gunicorn workers and starve every other endpoint on the service.
    races_by_round = {}
    offset = 0
    total = None
    for _ in range(50):  # hard cap: 50 pages = 5,000 result rows
        page = _fetch_jolpica(f"{base}/results.json?limit=100&offset={offset}")
        if not page:
            break
        mr = page.get("MRData", {})
        page_races = mr.get("RaceTable", {}).get("Races", [])
        if not page_races:
            break
        if total is None:
            try:
                total = int(mr.get("total", 0))
            except (TypeError, ValueError):
                total = 0
        for race in page_races:
            rnd = race.get("round")
            if not rnd or not race.get("Results"):
                continue
            existing = races_by_round.get(rnd)
            if existing is None:
                races_by_round[rnd] = race
            else:
                have = {res.get("Driver", {}).get("driverId") for res in existing.get("Results", [])}
                for res in race.get("Results", []):
                    did = res.get("Driver", {}).get("driverId")
                    if did not in have:
                        existing.setdefault("Results", []).append(res)
        offset += sum(len(r.get("Results", [])) for r in page_races)
        if total and offset >= total:
            break
    all_races = [races_by_round[k] for k in sorted(races_by_round, key=lambda x: int(x) if str(x).isdigit() else 0)]
    results_data = {"MRData": {"RaceTable": {"Races": all_races}}}

    races = races_data.get("MRData", {}).get("RaceTable", {}).get("Races", []) if races_data else []

    schedule = []
    for race in races:
        circ = race.get("Circuit", {})
        loc = circ.get("Location", {})
        country = loc.get("country", "")
        country_lower = country.lower()
        cc = COUNTRY_CODES.get(country_lower, country_lower[:2])
        rnd = int(race.get("round", 0))
        is_sprint = year >= 2022 and rnd in [3, 10, 17, 20]
        completed = bool(results_data and any(
            r.get("round") == str(rnd)
            for r in results_data.get("MRData", {}).get("RaceTable", {}).get("Races", [])
        ))
        schedule.append({
            "id": f"{year}_r{rnd}", "name": race.get("raceName", ""),
            "isSprint": is_sprint, "country": country, "countryCode": cc,
            "order": rnd, "completed": completed, "date": race.get("date", ""),
            "round": str(rnd), "circuitId": circ.get("circuitId", ""),
            "trackSlug": circ.get("circuitId", ""),
        })

    teams = []
    constructors = constructors_data.get("MRData", {}).get("ConstructorTable", {}).get("Constructors", []) if constructors_data else []
    for con in constructors:
        cid = con.get("constructorId", "")
        color_data = TEAM_COLORS_2026.get(cid, {"color": "#888888"})
        teams.append({
            "id": cid, "name": con.get("name", cid),
            "nationality": con.get("nationality", ""),
            "color": color_data.get("color", "#888888"),
            "secondaryColor": color_data.get("secondaryColor"),
        })

    drivers_list = []
    drivers_raw = drivers_data.get("MRData", {}).get("DriverTable", {}).get("Drivers", []) if drivers_data else []
    driver_constructor = {}
    results_races = results_data.get("MRData", {}).get("RaceTable", {}).get("Races", []) if results_data else []
    for race in results_races:
        for res in race.get("Results", []):
            drv = res.get("Driver", {})
            con = res.get("Constructor", {})
            did = drv.get("driverId", "")
            cid = con.get("constructorId", "")
            if did and cid:
                normalized = DRIVER_ID_MAP.get(did, did)
                driver_constructor[normalized] = cid
                driver_constructor[did] = cid

    for drv in drivers_raw:
        did = drv.get("driverId", "")
        if did not in driver_constructor:
            continue
        normalized_id = DRIVER_ID_MAP.get(did, did)
        drivers_list.append({
            "id": normalized_id,
            "code": drv.get("code", did[:3].upper()),
            "givenName": drv.get("givenName", ""),
            "familyName": drv.get("familyName", ""),
            "nationality": drv.get("nationality", ""),
            "team": driver_constructor.get(did, ""),
        })

    race_results = {}
    for race in results_races:
        rnd = int(race.get("round", 0))
        race_id = f"{year}_r{rnd}"
        results_list = []
        for res in race.get("Results", []):
            drv = res.get("Driver", {})
            con = res.get("Constructor", "")
            con_id = con.get("constructorId", "") if isinstance(con, dict) else str(con)
            pos = res.get("position")
            if pos is None:
                continue
            raw_did = drv.get("driverId", "")
            results_list.append({
                "driverId": DRIVER_ID_MAP.get(raw_did, raw_did),
                "teamId": con_id, "position": int(pos),
                "fastestLap": res.get("FastestLap") is not None,
            })
        if results_list:
            race_results[race_id] = results_list

    driver_standings, constructor_standings = _live_standings(year)
    result = {
        "schedule": schedule, "teams": teams, "drivers": drivers_list,
        "raceResults": race_results, "driverStandings": driver_standings,
        "constructorStandings": constructor_standings,
    }
    _INIT_CACHE[cache_key] = result
    return jsonify(result)


@app.route("/api/circuits", methods=["GET"])
def api_circuits():
    """Circuit slug list for the upstream frontend's track pages.
    Shape: {"circuits": [{circuitId, slug, fullName, country}, ...]} — the
    seasonDataSlice and tracks/[track].astro getStaticPaths both read
    data.circuits[]. (The old raceId→slug map matched no consumer.)
    """
    year = request.args.get("year", 2026, type=int)
    # Try SQLite first
    data = get_circuit_slugs()
    if data["circuits"]:
        return jsonify(data)
    # Fallback to live Jolpica
    base = f"https://api.jolpi.ca/ergast/f1/{year}"
    raw = _fetch_jolpica(f"{base}.json?limit=100")
    races = raw.get("MRData", {}).get("RaceTable", {}).get("Races", []) if raw else []
    seen = {}
    for race in races:
        circ = race.get("Circuit", {})
        cid = circ.get("circuitId", "")
        if not cid or cid in seen:
            continue
        seen[cid] = True
        seen.setdefault("_list", []).append({
            "circuitId": cid, "slug": cid,
            "fullName": cid.replace("_", " ").title(),
            "country": circ.get("Location", {}).get("country", ""),
        })
    return jsonify({"circuits": seen.get("_list", [])})


@app.route("/api/circuit", methods=["GET"])
def api_circuit():
    """Full race history for one circuit (track pages' data source):
    editions newest-first with the complete finishing classification per
    race plus aggregated stats — the CircuitHistory shape in the
    frontend's types/track.ts. Serves everything unlocked: the Flask API
    has no subscription layer.
    """
    circuit_id = request.args.get("circuitId", "", type=str).strip()
    if not circuit_id:
        return jsonify({"error": "circuitId query parameter is required"}), 400
    data = get_circuit_history(circuit_id)
    if data is None:
        return jsonify({"error": f"Unknown circuit: {circuit_id}"}), 404
    return jsonify(data)


# 3-class output: 1 = podium (P1-3), 2 = points (P4-10), 3 = out of points (P11+)
# -- matches what the nextjs predictor.tsx UI renders.
model = joblib.load("rffinal.pkl")

# encoding pinned explicitly: these files contain non-ASCII driver/GP
# names, and the locale default differs between Windows and Linux.
with open("id_maps.json", encoding="utf-8") as f:
    ID_MAPS = json.load(f)
with open("current_roster.json", encoding="utf-8") as f:
    ROSTER = json.load(f)

GP_IDS = ID_MAPS["GP_name"]
CONSTRUCTOR_IDS = ID_MAPS["constructor"]
DRIVER_IDS = ID_MAPS["driver"]
DRIVER_TEAM = ROSTER["driver_team"]
DRIVER_CONFIDENCE = ROSTER["driver_confidence"]
CONSTRUCTOR_RELIABILITY = ROSTER["constructor_reliability"]
# Championship snapshot entering the next race — point-in-time features for
# the retrained model (train_model.py's FEATURES contract). Points are
# share-of-leader ratios (0..1) to match the scale-invariant training
# features; driver form is the mean GRID->FINISH delta over the last <=5
# races (positive = gains places on race day), constructor form the team's
# mean race points over its last <=5 races.
DRIVER_CHAMP_POS = ROSTER.get("driver_champ_pos", {})
DRIVER_CHAMP_POINTS_RATIO = ROSTER.get("driver_champ_points_ratio", {})
CONSTRUCTOR_CHAMP_POS = ROSTER.get("constructor_champ_pos", {})
CONSTRUCTOR_CHAMP_POINTS_RATIO = ROSTER.get("constructor_champ_points_ratio", {})
DRIVER_RECENT_FORM = ROSTER.get("driver_recent_form", {})
CONSTRUCTOR_RECENT_FORM = ROSTER.get("constructor_recent_form", {})
# Pace & execution: driver's mean per-race median lap delta to the field
# median over last <=5 races (seconds, positive = slower), and the team's
# mean median pit-stop duration (seconds). Empty roster dicts (lap/pit data
# not yet fetched) fall back to the training priors (0.0), keeping the
# serving contract total regardless of fetch state.
DRIVER_LAP_PACE = ROSTER.get("driver_lap_pace_delta_s", {})
CONSTRUCTOR_PIT_TIME = ROSTER.get("constructor_pit_time_s", {})
# DNF-cause rates: mechanical failures (the car) and accident/collision
# DNFs (the driver's racecraft), lifetime-to-date = point-in-time for a
# future race. Serving fallback 0.10 matches training's FIRST_APPEARANCE_DNF_RATE.
CONSTRUCTOR_MECH_DNF_RATE = ROSTER.get("constructor_mech_dnf_rate", {})
DRIVER_ACC_DNF_RATE = ROSTER.get("driver_acc_dnf_rate", {})
# Street-circuit flag per GP name (walls compress the quali/pace
# relationship; a coarse track-character signal known pre-race).
GP_IS_STREET = ROSTER.get("gp_is_street", {})
# Per-GP median qualifying gap-to-pole (seconds) from the latest season's
# sessions, plus each driver's most recent actual gap. The frontend may
# send a real gap_to_pole when it has quali times; the per-GP median is
# the pre-race fallback so the feature is always populated.
GP_MEDIAN_GAP = ROSTER.get("gp_median_gap_to_pole", {})
DRIVER_LAST_GAP = ROSTER.get("driver_last_gap_to_pole", {})

# Column order the model was trained on (train_model.py FEATURES). The
# inference DataFrame is reindexed to this order explicitly — sklearn
# rejects a column-order mismatch, and dict order drifting from the
# training contract is exactly the kind of bug that only shows at
# request time otherwise.
PREDICT_FEATURES = [
    "GP_name", "quali_pos", "gap_to_pole", "constructor", "driver",
    "driver_confidence", "constructor_relaiblity",
    "driver_champ_pos", "driver_champ_points_ratio",
    "constructor_champ_pos", "constructor_champ_points_ratio",
    "driver_recent_form", "constructor_recent_form",
]
# Pruned post-verdict (MODEL_NOTES #9 + #7/#8): pace/pit and DNF-cause
# features measured as nulls/regressive and excluded from the contract.
# The roster still carries their values for experiment reproducibility;
# they are simply not fed to the production model.

# case-insensitive lookup helpers, since the frontend sends free-text names
_GP_LOOKUP = {name.lower(): name for name in GP_IDS}
_DRIVER_LOOKUP = {name.lower(): name for name in DRIVER_IDS}


MAX_GRID_POSITION = 40  # generous: modern grids are 20-26, historic ones larger


def _parse_predict_request(data):
    """Validate a /predictGrid body.

    Returns ((name, round, qualifying_pos), None) or (None, error message).
    qualifying_pos may arrive as a number or a numeric string (the Next.js
    predictor sends String(quali)).
    """
    if not isinstance(data, dict):
        return None, "Request body must be a JSON object"
    name, round_name = data.get("name"), data.get("round")
    if not isinstance(name, str) or not name.strip():
        return None, "name is required"
    if not isinstance(round_name, str) or not round_name.strip():
        return None, "round is required"
    raw_pos = data.get("qualifying_pos")
    if isinstance(raw_pos, bool):
        raw_pos = None
    try:
        qualifying_pos = int(str(raw_pos).strip())
    except (TypeError, ValueError):
        qualifying_pos = None
    if qualifying_pos is None or not 1 <= qualifying_pos <= MAX_GRID_POSITION:
        return None, f"qualifying_pos must be a whole number from 1 to {MAX_GRID_POSITION}"
    return (name.strip(), round_name.strip(), qualifying_pos), None


@app.route("/predictGrid", methods=["POST", "OPTIONS"])
def predict_driver_position():
    # Browsers preflight the JSON POST (Content-Type is not form-urlencoded).
    # The global CORS config (above) attaches the allowlist headers to this
    # response; the old route-level @cross_origin() used to short-circuit
    # preflights itself — without it, the request must not fall into the
    # view body, which would 400 on the empty payload.
    if request.method == "OPTIONS":
        return "", 204
    data = request.get_json(silent=True)
    parsed, error = _parse_predict_request(data)
    if error:
        return jsonify({"error": error}), 400
    driver_name_in, round_name_in, qualifying_pos = parsed

    driver_name = _DRIVER_LOOKUP.get(driver_name_in.lower())
    gp_name = _GP_LOOKUP.get(round_name_in.lower())

    if driver_name is None:
        return jsonify({"error": f"Unknown or inactive driver: {driver_name_in}"}), 400
    if gp_name is None:
        return jsonify({"error": f"Unknown Grand Prix: {round_name_in}"}), 400

    constructor_name = DRIVER_TEAM[driver_name]

    # gap-to-pole resolution, explicit (an `or`-chain would silently drop a
    # genuine 0.0 — the pole sitter's gap — because 0.0 is falsy):
    # 1. a real session gap from the request, 2. the driver's most recent
    # actual gap, 3. the per-GP median, 4. 0.0.
    request_gap = data.get("gap_to_pole")
    if not isinstance(request_gap, (int, float)) or isinstance(request_gap, bool):
        request_gap = DRIVER_LAST_GAP.get(driver_name)
    if not isinstance(request_gap, (int, float)):
        request_gap = GP_MEDIAN_GAP.get(gp_name, 0.0)

    row = {
        "GP_name": [GP_IDS[gp_name]],
        "quali_pos": [qualifying_pos],
        "constructor": [CONSTRUCTOR_IDS[constructor_name]],
        "driver": [DRIVER_IDS[driver_name]],
        "driver_confidence": [DRIVER_CONFIDENCE[driver_name]],
        "constructor_relaiblity": [CONSTRUCTOR_RELIABILITY[constructor_name]],
        # point-in-time championship standing entering the race (sentinel 0
        # if the driver/team has no snapshot — matches training's sentinels)
        "driver_champ_pos": [DRIVER_CHAMP_POS.get(driver_name, 0)],
        "driver_champ_points_ratio": [DRIVER_CHAMP_POINTS_RATIO.get(driver_name, 0)],
        "constructor_champ_pos": [CONSTRUCTOR_CHAMP_POS.get(constructor_name, 0)],
        "constructor_champ_points_ratio": [CONSTRUCTOR_CHAMP_POINTS_RATIO.get(constructor_name, 0)],
        # mean grid->finish delta over the driver's last <=5 races (neutral
        # 0.0 prior) and the team's mean last-N race points
        "driver_recent_form": [DRIVER_RECENT_FORM.get(driver_name, 0.0)],
        "constructor_recent_form": [CONSTRUCTOR_RECENT_FORM.get(constructor_name, 0.0)],
        # lap-pace delta (driver) and pit-stop time (constructor); 0.0 =
        # training's neutral prior when the roster lacks the data
        "lap_pace_delta_s": [DRIVER_LAP_PACE.get(driver_name, 0.0)],
        "constructor_pit_time_s": [CONSTRUCTOR_PIT_TIME.get(constructor_name, 0.0)],
        # DNF-cause rates (lifetime-to-date = point-in-time for a future race):
        # mechanical failures are the car's rate, accident/collision DNFs the
        # driver's racecraft rate
        "constructor_mech_dnf_rate": [CONSTRUCTOR_MECH_DNF_RATE.get(constructor_name, 0.10)],
        "driver_acc_dnf_rate": [DRIVER_ACC_DNF_RATE.get(driver_name, 0.10)],
        # street-circuit flag for this GP (0 if unknown)
        "is_street_circuit": [GP_IS_STREET.get(gp_name, 0)],
        # qualifying gap-to-pole in seconds (resolution above)
        "gap_to_pole": [request_gap],
    }

    df = pd.DataFrame(row)[PREDICT_FEATURES]
    prediction = model.predict(df)  # [1], [2], or [3]

    results = jsonify(prediction.tolist())
    results.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
    results.headers.add("Access-Control-Allow-Methods", "GET,PUT,POST,DELETE,OPTIONS")
    return results


@app.route("/roster", methods=["GET"])
def roster():
    """Lets the frontend fetch the current driver list, GP list, and
    driver->team pairings directly, instead of hardcoding them in the
    Next.js app too."""
    return jsonify({
        "drivers": sorted(DRIVER_IDS.keys()),
        "grandsPrix": sorted(GP_IDS.keys()),
        "driverTeam": DRIVER_TEAM,
        "season": ROSTER["latest_year"],
    })


@app.route("/health", methods=["GET"])
def health():
    """Health check endpoint for Railway."""
    return jsonify({"status": "ok", "seeded": is_seeded()})


@app.route("/api/admin/sync-season", methods=["POST"])
def admin_sync_season():
    """Ingest finished rounds into the LIVE database (results, completed
    flags, standings) and re-score the leaderboard — the production half
    of the nightly refresh: pushing the committed SQLite file only helps
    SQLite deploys; a DATABASE_URL install needs this call.

    Gated by the SYNC_ADMIN_TOKEN env var: unset, the route is a 404 like
    any unknown path (feature off must not advertise itself); wrong
    token, a 403. No session cookie is involved, so the CSRF Origin check
    does not apply — the header token is the whole credential, compared
    in constant time. The nightly workflow is the only intended caller."""
    expected = os.environ.get("SYNC_ADMIN_TOKEN", "")
    if not expected:
        return jsonify({"error": "not found"}), 404
    supplied = request.headers.get("X-Sync-Token", "")
    if not hmac.compare_digest(supplied, expected):
        return jsonify({"error": "invalid token"}), 403
    payload = request.get_json(force=False, silent=True) or {}
    try:
        year = int(payload.get("year", 2026))
    except (TypeError, ValueError):
        return jsonify({"error": "year must be an integer"}), 400
    from sync_season_db import sync_year
    try:
        return jsonify(sync_year(year)), 200
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001 — the caller is cron, not a human
        app.logger.exception("season sync failed")
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    # Local development only; production runs under gunicorn. The debugger
    # executes arbitrary code, so it is opt-in rather than always on.
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=8000)