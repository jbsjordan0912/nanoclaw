"""
FastAPI backend for the MLB at-bat simulator.
Wraps the existing simulator.py logic and exposes it as a REST API.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../data-pipeline"))

from fastapi import FastAPI, Query, HTTPException, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
from dotenv import load_dotenv
import asyncio, base64, time, json, hashlib, hmac, uuid, re
from datetime import datetime, timezone, timedelta

# Load backend .env first (Kalshi keys), then data-pipeline .env (Supabase etc.)
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
load_dotenv(os.path.join(os.path.dirname(__file__), "../../data-pipeline/.env"))

from supabase import create_client

# ---------------------------------------------------------------------------
# Feature switch. Every tab's code stays in the repo; this only decides what
# gets imported, warmed, or polled at startup so the box is not paying memory
# and CPU for pages nobody has open. Flip a feature back on by adding it to
# DASH_FEATURES (comma-separated) in the Render environment, no code change.
#   sim        ⚾ Sim        - simulator.py (Supabase pitch pulls, WP lookup)
#   batch      📊 1K         - sim_te + lightgbm models_te (~360 MB RSS when warm)
#   board      ⚾ Board      - MLB board startup warm (13-series Kalshi sweep)
#   plakata / hr / ff / spring - no startup work; listed so they can be gated later
#   cfb / nhl / research / upsets - on
# ---------------------------------------------------------------------------
FEATURES = {f.strip() for f in os.environ.get("DASH_FEATURES", "research,cfb,nhl,upsets,trades").split(",") if f.strip()}


def feature_on(name: str) -> bool:
    return name in FEATURES


class _FeatureOff:
    """Stand-in for a module whose feature is switched off: any attribute
    access answers 503 instead of importing the heavy dependency."""
    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, item):
        raise HTTPException(503, f"The {self._name} feature is switched off on this server (DASH_FEATURES).")


if feature_on("sim"):
    import simulator as sim
else:
    sim = _FeatureOff("sim")
print(f"[features] on: {sorted(FEATURES)}")

app = FastAPI(title="MLB At-Bat Simulator API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])

# ---------------------------------------------------------------------------
# Player search
# ---------------------------------------------------------------------------

@app.get("/api/players/search")
def search_players(q: str = Query(..., min_length=2)):
    """Search players by name. Returns [{id, name}]"""
    r = _supabase.table("players").select("mlbam_id,full_name")\
        .ilike("full_name", f"%{q}%").limit(10).execute()
    return [{"id": row["mlbam_id"], "name": row["full_name"]} for row in r.data]


# ---------------------------------------------------------------------------
# At-bat simulation
# ---------------------------------------------------------------------------

class SimRequest(BaseModel):
    batter_id: int
    pitcher_id: int
    seasons: list[int] = [2023, 2024, 2025]

RESULT_LABELS = {
    "strikeout":                  {"label": "Strikeout",        "emoji": "❌", "color": "#ef4444"},
    "walk":                       {"label": "Walk",             "emoji": "🚶", "color": "#3b82f6"},
    "single":                     {"label": "Single",           "emoji": "🎯", "color": "#22c55e"},
    "double":                     {"label": "Double",           "emoji": "💥", "color": "#22c55e"},
    "triple":                     {"label": "Triple",           "emoji": "🔥", "color": "#22c55e"},
    "home_run":                   {"label": "Home Run",         "emoji": "🚀", "color": "#f59e0b"},
    "field_out":                  {"label": "Out",              "emoji": "🧤", "color": "#ef4444"},
    "grounded_into_double_play":  {"label": "Double Play",      "emoji": "⚡", "color": "#ef4444"},
    "sac_fly":                    {"label": "Sac Fly",          "emoji": "🦅", "color": "#f97316"},
    "force_out":                  {"label": "Force Out",        "emoji": "🧤", "color": "#ef4444"},
}

@app.post("/api/simulate")
def simulate(req: SimRequest):
    """Run one at-bat simulation. Returns pitch-by-pitch data + result."""

    # -- Load batter
    batter_pitches = sim.fetch_batter_pitches(req.batter_id, seasons=req.seasons)
    if not batter_pitches:
        raise HTTPException(404, f"No pitch data for batter {req.batter_id}")

    batter_stand  = batter_pitches[0].get("stand", "R")
    pitcher_hand  = None  # will detect from pitcher data

    # -- Load pitcher
    pitcher_pitches = sim.fetch_pitcher_pitches(req.pitcher_id, seasons=req.seasons,
                                                batter_hand=batter_stand)
    if pitcher_pitches:
        pitcher_hand = pitcher_pitches[0].get("p_throws", "R")

    # Re-fetch batter filtered by pitcher hand
    batter_pitches = sim.fetch_batter_pitches(req.batter_id, seasons=req.seasons,
                                              pitcher_hand=pitcher_hand)

    # -- Look up names
    def _name(mlbam_id):
        r = _supabase.table("players").select("full_name").eq("mlbam_id", mlbam_id).limit(1).execute()
        return r.data[0]["full_name"] if r.data else str(mlbam_id)

    batter_name  = _name(req.batter_id)
    pitcher_name = _name(req.pitcher_id)

    # -- Build models
    batter_probs       = sim.build_count_probs(batter_pitches, seasons=req.seasons)
    pitcher_probs      = sim.build_count_probs(pitcher_pitches, seasons=req.seasons)
    batter_contact     = sim.build_contact_pool(batter_pitches)
    pitcher_contact    = sim.build_contact_pool(pitcher_pitches)
    batter_event_probs = sim.build_event_probs(batter_pitches)
    pitcher_selector   = sim.build_pitcher_pitch_selector(pitcher_pitches)

    # -- Simulate
    result = sim.simulate_at_bat(
        batter_name=batter_name,
        pitcher_name=pitcher_name,
        batter_probs=batter_probs,
        pitcher_probs=pitcher_probs,
        batter_contact_pool=batter_contact,
        pitcher_contact_pool=pitcher_contact,
        batter_event_probs=batter_event_probs,
        verbose=False,
        pitcher_pitch_selector=pitcher_selector,
        batter_pitches_raw=batter_pitches,
        return_data=True,
    )

    event      = result["result"]
    contact    = result.get("contact") or {}
    pitch_log  = result.get("pitch_log", [])
    meta       = RESULT_LABELS.get(event, {"label": event.replace("_"," ").title(), "emoji": "⚾", "color": "#6b7280"})

    # Build narrative for contact
    narrative = None
    if contact:
        ev  = contact.get("launch_speed")
        la  = contact.get("launch_angle")
        dist = contact.get("hit_distance_sc")
        bb  = contact.get("bb_type", "")
        traj_map = {"fly_ball": "fly ball", "ground_ball": "ground ball",
                    "line_drive": "line drive", "popup": "pop up"}
        traj = traj_map.get(bb, bb)
        parts = []
        if ev:  parts.append(f"{ev:.1f} mph EV")
        if la:  parts.append(f"{la:.1f}° LA")
        if dist and dist > 0: parts.append(f"{dist:.0f} ft")
        narrative = f"{traj.title()} — {', '.join(parts)}" if parts else traj.title()

    return {
        "batter_name":  batter_name,
        "pitcher_name": pitcher_name,
        "matchup":      f"{batter_stand}HB vs {pitcher_hand or '?'}HP",
        "result":       event,
        "result_label": meta["label"],
        "result_emoji": meta["emoji"],
        "result_color": meta["color"],
        "pitch_count":  result["pitches"],
        "narrative":    narrative,
        "contact":      {
            "ev":    round(contact["launch_speed"], 1) if contact.get("launch_speed") else None,
            "la":    round(contact["launch_angle"], 1) if contact.get("launch_angle") else None,
            "dist":  round(contact["hit_distance_sc"]) if contact.get("hit_distance_sc") else None,
            "bb_type": contact.get("bb_type"),
        } if contact else None,
        "pitches": pitch_log,
    }


# ---------------------------------------------------------------------------
# TE engine — 1,000-AB batch simulation (vendored: atbat_engine + models_te)
# ---------------------------------------------------------------------------

if feature_on("batch"):
    import sim_te

    @app.on_event("startup")
    def _warm_te():
        try:
            sim_te.warm()
        except Exception as e:
            print(f"[sim_te] warm failed (lazy-load on first request): {e}")
else:
    sim_te = _FeatureOff("1K batch sim")

class BatchSimRequest(BaseModel):
    batter_id: int
    pitcher_id: int
    n: int = 1000

@app.post("/api/simulate1k")
def simulate1k(req: BatchSimRequest):
    """Run n at-bats (TE engine) for a matchup. Returns one played-out AB plus
    aggregates: avg AB length, 1st-pitch velo, pitch distribution, outcomes."""
    n = max(1, min(req.n, 5000))
    try:
        return sim_te.simulate_session(req.batter_id, req.pitcher_id, n=n)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/health")
def health():
    try:
        wp_size = len(sim._WP_LOOKUP)
    except Exception:
        wp_size = -1
    try:
        bc = sim._BATTER_CACHE
        bc_size = len(bc) if bc else 0
    except Exception:
        bc_size = -1
    return {"status": "ok", "wp_table_size": wp_size, "batter_cache_size": bc_size}


# ---------------------------------------------------------------------------
# Win probability
# ---------------------------------------------------------------------------

class WPRequest(BaseModel):
    inning: int = 7
    topbot: str = "Bot"
    outs: int = 1
    on_1b: bool = False
    on_2b: bool = False
    on_3b: bool = False
    bat_score: int = 0
    fld_score: int = 0
    batting_lineup: Optional[list[int]] = None
    fielding_pitcher: Optional[int] = None
    season: int = 2024
    kalshi_price: Optional[float] = None  # 0.0-1.0

from typing import Optional

@app.post("/api/wp")
def win_probability(req: WPRequest):
    """Calculate win probability + outcome WPA table for a game state."""
    result = sim.run_game_state_wp(
        inning=req.inning,
        topbot=req.topbot,
        outs=req.outs,
        on_1b=req.on_1b,
        on_2b=req.on_2b,
        on_3b=req.on_3b,
        bat_score=req.bat_score,
        fld_score=req.fld_score,
        batting_lineup_ids=req.batting_lineup,
        fielding_pitcher_id=req.fielding_pitcher,
        season=req.season,
        return_data=True,
    )
    if req.kalshi_price is not None:
        result["kalshi_price"] = req.kalshi_price
        result["edge"] = round(result["adjusted_wp"] - req.kalshi_price, 4)
    return result


# ---------------------------------------------------------------------------
# MLB live game data
# ---------------------------------------------------------------------------

MLB_API = "https://statsapi.mlb.com/api/v1"

@app.get("/api/games/today")
async def games_today():
    """Return today's MLB games (ET date, not UTC — catches late-night games)."""
    import httpx
    from datetime import datetime, timezone, timedelta
    # Use ET date so 8:30 PM ET games on the 26th aren't missed
    now_utc = datetime.now(timezone.utc)
    et_now = now_utc - timedelta(hours=4)
    today_et = et_now.strftime("%Y-%m-%d")
    tomorrow_utc = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d")

    seen = set()
    games = []
    async with httpx.AsyncClient(timeout=10.0) as client:
        # Fetch both today (ET) and tomorrow (UTC) to catch late-night games
        for date in (today_et, tomorrow_utc):
            r = await client.get(f"{MLB_API}/schedule", params={
                "sportId": 1, "date": date, "hydrate": "linescore"
            })
            for d in r.json().get("dates", []):
                for g in d.get("games", []):
                    if g["gamePk"] in seen:
                        continue
                    seen.add(g["gamePk"])
                    # Only include games that fall on today's ET date
                    game_time = g.get("gameDate", "")
                    if game_time:
                        try:
                            gt = datetime.fromisoformat(game_time.replace("Z", "+00:00"))
                            game_et = gt - timedelta(hours=4)
                            if game_et.strftime("%Y-%m-%d") != today_et:
                                continue
                        except Exception:
                            pass
                    ls = g.get("linescore", {})
                    status = g["status"]["abstractGameState"]
                    games.append({
                        "game_pk":    g["gamePk"],
                        "status":     status,
                        "away_team":  g["teams"]["away"]["team"]["name"],
                        "home_team":  g["teams"]["home"]["team"]["name"],
                        "away_id":    g["teams"]["away"]["team"]["id"],
                        "home_id":    g["teams"]["home"]["team"]["id"],
                        "away_score": g["teams"]["away"].get("score"),
                        "home_score": g["teams"]["home"].get("score"),
                        "inning":     ls.get("currentInning"),
                        "inning_half": ls.get("inningHalf"),
                        "game_time":  game_time,
                    })
    return games


# ---------------------------------------------------------------------------
# Matchup research
# ---------------------------------------------------------------------------

@app.get("/api/matchups/today")
async def matchups_today():
    """Get today's games with probable pitchers and active rosters."""
    import httpx
    today_str = (datetime.now(timezone.utc) - timedelta(hours=4)).strftime("%Y-%m-%d")

    async with httpx.AsyncClient(timeout=10.0) as client:
        # Get schedule with probable pitchers
        r = await client.get(f"{MLB_API}/schedule", params={
            "sportId": 1, "date": today_str, "hydrate": "probablePitcher",
        })
        games = []
        for d in r.json().get("dates", []):
            for g in d.get("games", []):
                away = g["teams"]["away"]
                home = g["teams"]["home"]
                ap = away.get("probablePitcher", {})
                hp = home.get("probablePitcher", {})
                games.append({
                    "game_pk": g["gamePk"],
                    "away_team": away["team"]["name"],
                    "home_team": home["team"]["name"],
                    "away_team_id": away["team"]["id"],
                    "home_team_id": home["team"]["id"],
                    "away_starter": {"id": ap.get("id"), "name": ap.get("fullName", "TBD")},
                    "home_starter": {"id": hp.get("id"), "name": hp.get("fullName", "TBD")},
                    "status": g["status"]["abstractGameState"],
                    "game_time": g.get("gameDate"),
                })
    return games


@app.get("/api/matchups/roster/{team_id}")
async def matchup_roster(team_id: int):
    """Get active roster for a team split by pitchers and hitters."""
    import httpx
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{MLB_API}/teams/{team_id}/roster", params={
            "rosterType": "active", "season": 2026,
        })
    roster = r.json().get("roster", [])
    pitchers = [{"id": p["person"]["id"], "name": p["person"]["fullName"]}
                for p in roster if p.get("position", {}).get("abbreviation") == "P"]
    hitters = [{"id": p["person"]["id"], "name": p["person"]["fullName"],
                "position": p.get("position", {}).get("abbreviation", "?")}
               for p in roster if p.get("position", {}).get("abbreviation") != "P"]
    return {"pitchers": pitchers, "hitters": hitters}


@app.get("/api/matchups/bvp")
async def batter_vs_pitcher(batter_id: int, pitcher_id: int):
    """Get batter vs pitcher historical stats from Statcast data."""
    all_data = []
    offset = 0
    while True:
        batch = _supabase.table("mlb_pitches")\
            .select("events,launch_speed,launch_angle,pitch_type,pitch_name,description,bb_type,hit_distance_sc,stand")\
            .eq("batter", batter_id)\
            .eq("pitcher", pitcher_id)\
            .eq("game_type", "R")\
            .range(offset, offset + 999)\
            .execute()
        all_data.extend(batch.data or [])
        if len(batch.data or []) < 1000:
            break
        offset += 1000

    pitches = all_data
    if not pitches:
        return {"pa": 0, "ab": 0, "hits": 0, "hr": 0, "k": 0, "bb": 0,
                "avg": None, "slg": None, "pitches_seen": 0, "pitch_types": {}, "stand": None}

    # Get batter stance
    stand = next((p.get("stand") for p in pitches if p.get("stand")), None)

    # Count plate appearances and outcomes
    pa = 0
    ab = 0
    hits = 0
    singles = 0
    doubles = 0
    triples = 0
    hr = 0
    k = 0
    bb = 0
    hbp = 0
    evs = []
    las = []
    pitch_types = {}

    seen_events = set()
    for p in pitches:
        # Count pitch types
        pt = p.get("pitch_name") or p.get("pitch_type") or "Unknown"
        pitch_types[pt] = pitch_types.get(pt, 0) + 1

        event = p.get("events")
        if not event:
            continue

        pa += 1
        if event == "walk":
            bb += 1
        elif event == "hit_by_pitch":
            hbp += 1
        elif event == "strikeout":
            k += 1
            ab += 1
        elif event == "sac_fly" or event == "sac_bunt":
            pass  # not an AB
        else:
            ab += 1
            if event == "single":
                hits += 1
                singles += 1
            elif event == "double":
                hits += 1
                doubles += 1
            elif event == "triple":
                hits += 1
                triples += 1
            elif event == "home_run":
                hits += 1
                hr += 1

        ev = p.get("launch_speed")
        la = p.get("launch_angle")
        if ev is not None:
            evs.append(ev)
        if la is not None:
            las.append(la)

    avg = round(hits / ab, 3) if ab > 0 else None
    total_bases = singles + doubles * 2 + triples * 3 + hr * 4
    slg = round(total_bases / ab, 3) if ab > 0 else None
    obp = round((hits + bb + hbp) / pa, 3) if pa > 0 else None
    avg_ev = round(sum(evs) / len(evs), 1) if evs else None
    avg_la = round(sum(las) / len(las), 1) if las else None

    return {
        "pa": pa, "ab": ab, "hits": hits, "hr": hr, "k": k, "bb": bb,
        "singles": singles, "doubles": doubles, "triples": triples,
        "avg": avg, "slg": slg, "obp": obp,
        "avg_ev": avg_ev, "avg_la": avg_la,
        "pitches_seen": len(pitches),
        "pitch_types": pitch_types,
        "stand": stand,
    }


@app.get("/api/matchups/team-vs-pitcher")
async def team_vs_pitcher(team_id: int, pitcher_id: int):
    """Get all hitters on a team's active roster and their stats vs a specific pitcher."""
    import httpx
    # Get roster
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{MLB_API}/teams/{team_id}/roster", params={
            "rosterType": "active", "season": 2026,
        })
    roster = r.json().get("roster", [])
    hitters = [{"id": p["person"]["id"], "name": p["person"]["fullName"],
                "position": p.get("position", {}).get("abbreviation", "?")}
               for p in roster if p.get("position", {}).get("abbreviation") != "P"]

    # Get BvP for each hitter
    results = []
    for h in hitters:
        bvp = await batter_vs_pitcher(h["id"], pitcher_id)
        results.append({
            "batter_id": h["id"],
            "batter_name": h["name"],
            "position": h["position"],
            **bvp,
        })

    # Sort by PA descending
    results.sort(key=lambda x: x["pa"], reverse=True)
    return results


@app.get("/api/matchups/pitcher-stats/{pitcher_id}")
async def pitcher_stats(pitcher_id: int, season: int = 2025, batter_hand: str = ""):
    """Get pitcher stats computed from Statcast data.
    batter_hand: "" (all), "L", or "R"
    """
    # Compute stats from Statcast pitch data (paginate to get all rows)
    all_pitches = []
    offset = 0
    page_size = 1000
    while True:
        query = _supabase.table("mlb_pitches")\
            .select("events,description,outs_when_up,inning,stand")\
            .eq("pitcher", pitcher_id)\
            .eq("game_type", "R")\
            .eq("game_year", season)
        if batter_hand:
            query = query.eq("stand", batter_hand)
        result = query.range(offset, offset + page_size - 1).execute()
        batch = result.data or []
        all_pitches.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size

    class _Pitches:
        data = all_pitches
    pitches = _Pitches()

    pa = 0
    ab = 0
    hits = 0
    hr = 0
    bb = 0
    hbp = 0
    k = 0
    singles = 0
    doubles = 0
    triples = 0
    outs = 0  # count outs explicitly
    total_pitches = len(pitches.data)

    # Events that record outs and how many
    OUT_EVENTS = {
        "strikeout": 1, "field_out": 1, "force_out": 1,
        "fielders_choice": 1, "fielders_choice_out": 1,
        "sac_fly": 1, "sac_bunt": 1, "sac_fly_double_play": 2,
        "grounded_into_double_play": 2, "double_play": 2,
        "triple_play": 3, "strikeout_double_play": 2,
    }

    for p in pitches.data:
        event = p.get("events")
        if not event or event == "truncated_pa":
            continue
        pa += 1

        # Count outs
        if event in OUT_EVENTS:
            outs += OUT_EVENTS[event]

        if event in ("walk", "intent_walk"):
            bb += 1
        elif event == "hit_by_pitch":
            hbp += 1
        elif event == "strikeout":
            k += 1
            ab += 1
        elif event in ("sac_fly", "sac_bunt"):
            pass  # not an AB
        else:
            ab += 1
            if event == "single":
                hits += 1
                singles += 1
            elif event == "double":
                hits += 1
                doubles += 1
            elif event == "triple":
                hits += 1
                triples += 1
            elif event == "home_run":
                hits += 1
                hr += 1

    baa = round(hits / ab, 3) if ab > 0 else None
    obpa = round((hits + bb + hbp) / pa, 3) if pa > 0 else None
    slga = round((singles + doubles * 2 + triples * 3 + hr * 4) / ab, 3) if ab > 0 else None
    k_pct = round(k / pa * 100, 1) if pa > 0 else None
    bb_pct = round(bb / pa * 100, 1) if pa > 0 else None
    # Compute WHIP from our data (outs we counted)
    ip_decimal = outs / 3
    whip = round((bb + hits) / ip_decimal, 2) if ip_decimal > 1 else None

    # Pull ERA, IP, WHIP from MLB Stats API (accurate, not split by hand)
    era = None
    ip = None
    mlb_whip = None
    if not batter_hand:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(f"{MLB_API}/people/{pitcher_id}/stats", params={
                    "stats": "season", "season": season, "group": "pitching",
                })
                for s in r.json().get("stats", []):
                    for split in s.get("splits", []):
                        stat = split.get("stat", {})
                        era = stat.get("era")
                        ip = stat.get("inningsPitched")
                        mlb_whip = stat.get("whip")
                        if mlb_whip:
                            whip = float(mlb_whip)
        except Exception:
            pass

    # If no MLB API IP (hand splits), compute from our outs in baseball notation
    if ip is None:
        full_innings = outs // 3
        partial = outs % 3
        ip = f"{full_innings}.{partial}" if partial > 0 else str(full_innings)

    return {
        "pitcher_id": pitcher_id,
        "season": season,
        "pa": pa,
        "ab": ab,
        "ip": ip,
        "era": era,
        "baa": baa,
        "obpa": obpa,
        "slga": slga,
        "whip": whip,
        "k_pct": k_pct,
        "bb_pct": bb_pct,
        "hits": hits,
        "hr": hr,
        "k": k,
        "bb": bb,
        "total_pitches": total_pitches,
    }


@app.get("/api/matchups/pitch-mix/{pitcher_id}")
async def pitcher_pitch_mix(pitcher_id: int, period: str = "2026", batter_hand: str = ""):
    """
    Get a pitcher's pitch mix breakdown.
    period: "2026", "2025", "2024", "last10", "last5", "last3"
    batter_hand: "" (all), "L", or "R"
    """
    # Determine filter
    if period.startswith("last"):
        n_games = int(period.replace("last", ""))
        # Get the pitcher's most recent game_pks
        recent = _supabase.table("mlb_pitches")\
            .select("game_pk,game_date")\
            .eq("pitcher", pitcher_id)\
            .eq("game_type", "R")\
            .order("game_date", desc=True)\
            .limit(5000)\
            .execute()
        # Get unique game_pks in order
        seen = set()
        game_pks = []
        for r in recent.data:
            if r["game_pk"] not in seen:
                seen.add(r["game_pk"])
                game_pks.append(r["game_pk"])
            if len(game_pks) >= n_games:
                break
        if not game_pks:
            return {"pitches": 0, "mix": [], "period": period}
        # Fetch all pitches from those games (paginated)
        all_pitches = []
        offset = 0
        while True:
            query = _supabase.table("mlb_pitches")\
                .select("pitch_name,pitch_type,description,release_speed,plate_x,plate_z,events,launch_speed,launch_angle,stand,p_throws")\
                .eq("pitcher", pitcher_id)\
                .eq("game_type", "R")\
                .in_("game_pk", game_pks)
            if batter_hand:
                query = query.eq("stand", batter_hand)
            batch = query.range(offset, offset + 999).execute()
            all_pitches.extend(batch.data or [])
            if len(batch.data or []) < 1000:
                break
            offset += 1000
    else:
        # Season filter (paginated)
        year = int(period)
        all_pitches = []
        offset = 0
        while True:
            query = _supabase.table("mlb_pitches")\
                .select("pitch_name,pitch_type,description,release_speed,plate_x,plate_z,events,launch_speed,launch_angle,stand,p_throws")\
                .eq("pitcher", pitcher_id)\
                .eq("game_type", "R")\
                .eq("game_year", year)
            if batter_hand:
                query = query.eq("stand", batter_hand)
            batch = query.range(offset, offset + 999).execute()
            all_pitches.extend(batch.data or [])
            if len(batch.data or []) < 1000:
                break
            offset += 1000

    pitches = all_pitches
    if not pitches:
        return {"pitches": 0, "mix": [], "period": period, "throws": None}

    # Get pitcher handedness from first pitch
    throws = next((p.get("p_throws") for p in pitches if p.get("p_throws")), None)

    # Aggregate by pitch type
    types = {}
    for p in pitches:
        name = p.get("pitch_name") or p.get("pitch_type") or "Unknown"
        if name not in types:
            types[name] = {
                "count": 0, "speeds": [], "whiffs": 0, "swings": 0,
                "called_strikes": 0, "balls": 0, "in_play": 0,
                "hits": 0, "evs": [],
            }
        t = types[name]
        t["count"] += 1
        spd = p.get("release_speed")
        if spd is not None:
            t["speeds"].append(spd)

        desc = p.get("description", "")
        if desc in ("swinging_strike", "swinging_strike_blocked"):
            t["whiffs"] += 1
            t["swings"] += 1
        elif desc in ("foul", "foul_tip", "foul_bunt"):
            t["swings"] += 1
        elif desc in ("hit_into_play", "hit_into_play_score", "hit_into_play_no_out"):
            t["swings"] += 1
            t["in_play"] += 1
            ev = p.get("events")
            if ev in ("single", "double", "triple", "home_run"):
                t["hits"] += 1
            evs = p.get("launch_speed")
            if evs is not None:
                t["evs"].append(evs)
        elif desc == "called_strike":
            t["called_strikes"] += 1
        elif desc == "ball":
            t["balls"] += 1

    total = len(pitches)
    mix = []
    for name, t in sorted(types.items(), key=lambda x: -x[1]["count"]):
        # Filter out noise — misclassified pitches under 2%
        if t["count"] / total < 0.02:
            continue
        avg_velo = round(sum(t["speeds"]) / len(t["speeds"]), 1) if t["speeds"] else None
        whiff_rate = round(t["whiffs"] / t["swings"] * 100, 1) if t["swings"] > 0 else None
        avg_ev = round(sum(t["evs"]) / len(t["evs"]), 1) if t["evs"] else None
        mix.append({
            "name": name,
            "count": t["count"],
            "pct": round(t["count"] / total * 100, 1),
            "avg_velo": avg_velo,
            "whiff_rate": whiff_rate,
            "called_strike_pct": round(t["called_strikes"] / t["count"] * 100, 1),
            "ball_pct": round(t["balls"] / t["count"] * 100, 1),
            "in_play": t["in_play"],
            "hits": t["hits"],
            "avg_ev_against": avg_ev,
        })

    return {"pitches": total, "mix": mix, "period": period, "throws": throws}


@app.get("/api/games/{game_pk}/state")
async def game_state(game_pk: int):
    """Return full live game state for a game — for auto-mode polling."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"https://statsapi.mlb.com/api/v1.1/game/{game_pk}/feed/live")
        if r.status_code != 200:
            return {"error": "Game not found", "status": "Unknown"}

        data    = r.json()
        ls      = data.get("liveData", {}).get("linescore", {})
        gd      = data.get("gameData", {})
        bx      = data.get("liveData", {}).get("boxscore", {})

        status = gd.get("status", {}).get("abstractGameState", "Preview")
        if status == "Preview":
            return {
                "game_pk": game_pk, "status": "Preview",
                "away_team": gd.get("teams", {}).get("away", {}).get("name", "?"),
                "home_team": gd.get("teams", {}).get("home", {}).get("name", "?"),
                "inning": 1, "topbot": "Top", "outs": 0,
                "on_1b": False, "on_2b": False, "on_3b": False,
                "bat_score": 0, "fld_score": 0,
                "balls": 0, "strikes": 0,
                "batting_team": gd.get("teams", {}).get("away", {}).get("name", "?"),
                "fielding_team": gd.get("teams", {}).get("home", {}).get("name", "?"),
                "pitcher_id": None, "pitcher_name": None,
                "batting_lineup": [], "fielding_lineup": [],
                "batter": {"id": None, "name": None},
            }

        inning_half = ls.get("inningHalf", "Top")
        topbot      = "Bot" if inning_half == "Bottom" else "Top"
        is_top      = topbot == "Top"

        away_runs = ls.get("teams", {}).get("away", {}).get("runs", 0)
        home_runs = ls.get("teams", {}).get("home", {}).get("runs", 0)
        bat_score = away_runs if is_top else home_runs
        fld_score = home_runs if is_top else away_runs

        offense = ls.get("offense", {})

        # Current pitcher (defense side)
        defense  = ls.get("defense", {})
        pitcher  = defense.get("pitcher", {})
        pitcher_id   = pitcher.get("id")
        pitcher_name = pitcher.get("fullName")

        # Build lineups from boxscore
        def lineup(side):
            players = bx.get("teams", {}).get(side, {}).get("players", {})
            batters = [(v["battingOrder"], v["person"]["id"], v["person"]["fullName"])
                       for v in players.values() if v.get("battingOrder")]
            return [{"id": bid, "name": name}
                    for _, bid, name in sorted(batters, key=lambda x: x[0])]

        batting_side  = "away" if is_top else "home"
        fielding_side = "home" if is_top else "away"

        return {
            "game_pk":    game_pk,
            "status":     gd.get("status", {}).get("abstractGameState", "Unknown"),
            "inning":     ls.get("currentInning", 1),
            "topbot":     topbot,
            "outs":       ls.get("outs", 0),
            "on_1b":      bool(offense.get("first")),
            "on_2b":      bool(offense.get("second")),
            "on_3b":      bool(offense.get("third")),
            "bat_score":  bat_score,
            "fld_score":  fld_score,
            "away_team":  gd.get("teams", {}).get("away", {}).get("name", "?"),
            "home_team":  gd.get("teams", {}).get("home", {}).get("name", "?"),
            "batting_team":  gd.get("teams", {}).get(batting_side, {}).get("name", "?"),
            "fielding_team": gd.get("teams", {}).get(fielding_side, {}).get("name", "?"),
            "pitcher_id":   pitcher_id,
            "pitcher_name": pitcher_name,
            "balls":        ls.get("balls", 0),
            "strikes":      ls.get("strikes", 0),
            "batting_lineup":  lineup(batting_side),
            "fielding_lineup": lineup(fielding_side),
            "batter": {
                "id":   offense.get("batter", {}).get("id"),
                "name": offense.get("batter", {}).get("fullName"),
            },
        }
    except Exception as e:
        return {"error": str(e), "status": "Unknown"}


# ---------------------------------------------------------------------------
# Kalshi helpers
# ---------------------------------------------------------------------------

KALSHI_API_BASE = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_WS_URL   = "wss://api.elections.kalshi.com/trade-api/ws/v2"

def _kalshi_auth_headers(method: str, path: str) -> dict:
    """Build RSA-PSS signed headers for Kalshi API auth."""
    key_id   = os.environ.get("KALSHI_API_KEY_ID", "")
    if not key_id:
        return {}
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
        # Support key as env var (Render) or file path (local dev)
        key_content = os.environ.get("KALSHI_PRIVATE_KEY", "")
        if key_content:
            # Env var: key PEM content directly (replace literal \n if needed)
            key_bytes = key_content.replace("\\n", "\n").encode()
        else:
            key_path = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "")
            if not key_path:
                return {}
            if not os.path.isabs(key_path):
                key_path = os.path.join(os.path.dirname(__file__), key_path)
            with open(key_path, "rb") as f:
                key_bytes = f.read()
        private_key = serialization.load_pem_private_key(key_bytes, password=None)
        ts  = str(int(time.time() * 1000))
        msg = (ts + method.upper() + path).encode()
        sig = private_key.sign(
            msg,
            asym_padding.PSS(
                mgf=asym_padding.MGF1(hashes.SHA256()),
                salt_length=asym_padding.PSS.MAX_LENGTH,
            ),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY":       key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        }
    except Exception:
        return {}


# Kalshi uses shortened city names — map MLB full names → Kalshi title fragments
_MLB_KALSHI_NAME = {
    "arizona diamondbacks":  "arizona",
    "atlanta braves":        "atlanta",
    "baltimore orioles":     "baltimore",
    "boston red sox":        "boston",
    "chicago cubs":          "chicago c",
    "chicago white sox":     "chicago w",
    "cincinnati reds":       "cincinnati",
    "cleveland guardians":   "cleveland",
    "colorado rockies":      "colorado",
    "detroit tigers":        "detroit",
    "houston astros":        "houston",
    "kansas city royals":    "kansas city",
    "los angeles angels":    "los angeles a",
    "los angeles dodgers":   "los angeles d",
    "miami marlins":         "miami",
    "milwaukee brewers":     "milwaukee",
    "minnesota twins":       "minnesota",
    "new york mets":         "new york m",
    "new york yankees":      "new york y",
    "athletics":             "a's",
    "oakland athletics":     "a's",
    "philadelphia phillies": "philadelphia",
    "pittsburgh pirates":    "pittsburgh",
    "san diego padres":      "san diego",
    "san francisco giants":  "san francisco",
    "seattle mariners":      "seattle",
    "st. louis cardinals":   "st. louis",
    "tampa bay rays":        "tampa bay",
    "texas rangers":         "texas",
    "toronto blue jays":     "toronto",
    "washington nationals":  "washington",
}

def _kalshi_name(team: str) -> str:
    """Convert MLB full team name to Kalshi title fragment for matching."""
    t = team.lower().strip()
    return _MLB_KALSHI_NAME.get(t, t)


@app.get("/api/kalshi/price")
async def kalshi_price(home_team: str = "", away_team: str = ""):
    """Fetch live Kalshi price for an MLB game."""
    import httpx
    home_k = _kalshi_name(home_team)
    away_k  = _kalshi_name(away_team)
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            seen, all_markets = set(), []
            for status in ("active", "open"):
                r = await client.get(
                    f"{KALSHI_API_BASE}/markets",
                    params={"series_ticker": "KXMLBGAME", "status": status, "limit": 200},
                    headers={"accept": "application/json"},
                )
                if r.status_code == 200:
                    for m in r.json().get("markets", []):
                        if m.get("ticker") and m["ticker"] not in seen:
                            seen.add(m["ticker"])
                            all_markets.append(m)

            matched = [
                m for m in all_markets
                if home_k and away_k
                and home_k in (m.get("title") or "").lower()
                and away_k in (m.get("title") or "").lower()
            ]
            if not matched:
                return {"price": None, "error": "No matching market found"}

            def _market_info(m):
                yb = _parse_dollars(m.get("yes_bid_dollars") or m.get("yes_bid"))
                ya = _parse_dollars(m.get("yes_ask_dollars") or m.get("yes_ask"))
                lp = _parse_dollars(m.get("last_price_dollars") or m.get("last_price"))
                price = None
                if yb > 0 and ya > 0: price = round((yb + ya) / 2, 4)
                elif lp > 0:          price = round(lp, 4)
                elif ya > 0:          price = round(ya, 4)
                elif yb > 0:          price = round(yb, 4)
                return {
                    "price":        price,
                    "yes_bid":      round(yb, 4),
                    "yes_ask":      round(ya, 4),
                    "last_price":   round(lp, 4),
                    "market_title": m.get("title"),
                    "subtitle":     m.get("yes_sub_title"),
                    "ticker":       m.get("ticker"),
                    "volume":       _parse_volume(m),
                }

            primary = max(matched, key=lambda m: _parse_volume(m))
            other   = next((m for m in matched if m != primary), None)
            result  = _market_info(primary)
            result["other"] = _market_info(other) if other else None
            return result
    except Exception as e:
        return {"price": None, "error": str(e)}


def _parse_dollars(val) -> float:
    """Parse Kalshi dollar strings like '0.5400' or cent ints like 54 to float 0-1."""
    if val is None:
        return 0.0
    if isinstance(val, str):
        try:
            return float(val)
        except ValueError:
            return 0.0
    # If it's an int/float > 1, it's in cents
    if isinstance(val, (int, float)) and val > 1:
        return val / 100
    return float(val)


def _parse_volume(m) -> int:
    """Extract volume from either volume_fp (list) or volume (detail) field."""
    for key in ("volume_fp", "volume", "volume_24h_fp"):
        v = m.get(key)
        if v is not None:
            try:
                return int(float(v))
            except (ValueError, TypeError):
                pass
    return 0


@app.get("/api/kalshi/prices/all")
async def kalshi_prices_all():
    """Fetch all active Kalshi MLB markets grouped by game with real prices."""
    import httpx, re

    def _best_price(m):
        yb = _parse_dollars(m.get("yes_bid_dollars") or m.get("yes_bid"))
        ya = _parse_dollars(m.get("yes_ask_dollars") or m.get("yes_ask"))
        lp = _parse_dollars(m.get("last_price_dollars") or m.get("last_price"))
        if yb > 0 and ya > 0: return round((yb + ya) / 2, 4)
        if lp > 0:             return round(lp, 4)
        if ya > 0:             return round(ya, 4)
        if yb > 0:             return round(yb, 4)
        return None

    def _fmt(m):
        yb = _parse_dollars(m.get("yes_bid_dollars") or m.get("yes_bid"))
        ya = _parse_dollars(m.get("yes_ask_dollars") or m.get("yes_ask"))
        lp = _parse_dollars(m.get("last_price_dollars") or m.get("last_price"))
        return {
            "ticker":     m.get("ticker"),
            "title":      m.get("title") or m.get("yes_sub_title"),
            "subtitle":   m.get("yes_sub_title"),
            "price":      _best_price(m),
            "yes_bid":    round(yb, 4),
            "yes_ask":    round(ya, 4),
            "last_price": round(lp, 4),
            "volume":     _parse_volume(m),
        }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Single request gets all data — list endpoint has _dollars fields
            seen = set()
            all_markets = []
            for status in ("active", "open"):
                r = await client.get(
                    f"{KALSHI_API_BASE}/markets",
                    params={"series_ticker": "KXMLBGAME", "status": status, "limit": 200},
                    headers={"accept": "application/json"},
                )
                if r.status_code == 200:
                    for m in r.json().get("markets", []):
                        t = m.get("ticker")
                        if t and t not in seen:
                            seen.add(t)
                            all_markets.append(m)

            # Group by game (strip team code suffix from ticker)
            games = {}
            for m in all_markets:
                ticker = m.get("ticker", "")
                game_key = re.sub(r"-[A-Z]{2,4}$", "", ticker)
                if game_key not in games:
                    games[game_key] = []
                games[game_key].append(_fmt(m))

            # Sort games by total volume desc
            game_list = []
            for key, markets in games.items():
                markets.sort(key=lambda x: x["volume"], reverse=True)
                total_vol = sum(m["volume"] for m in markets)
                game_list.append({
                    "game_key":     key,
                    "markets":      markets,
                    "total_volume": total_vol,
                    "title":        markets[0]["title"] if markets else key,
                })
            game_list.sort(key=lambda g: g["total_volume"], reverse=True)

            return {"games": game_list, "count": len(game_list)}
    except Exception as e:
        return {"games": [], "error": str(e)}


# ---------------------------------------------------------------------------
# Trading auth
# ---------------------------------------------------------------------------

TRADE_PASSWORD = os.environ.get("PLAKATA_PASSWORD", "")

class TradeAuthRequest(BaseModel):
    password: str

TRADE_TOKEN_TTL = timedelta(days=7)

def _mint_trade_token() -> str:
    """Token = '<expiry_epoch>.<hmac>', valid until expiry. Survives UTC rollover."""
    exp = int((datetime.now(timezone.utc) + TRADE_TOKEN_TTL).timestamp())
    sig = hmac.new(TRADE_PASSWORD.encode(), str(exp).encode(), hashlib.sha256).hexdigest()[:32]
    return f"{exp}.{sig}"


@app.post("/api/auth/trade")
async def auth_trade(body: TradeAuthRequest):
    """Verify trading password. Returns token if correct."""
    if not TRADE_PASSWORD:
        return {"ok": False, "error": "Trading not configured"}
    if body.password == TRADE_PASSWORD:
        return {"ok": True, "token": _mint_trade_token()}
    return {"ok": False, "error": "Wrong password"}


def _verify_trade_token(token: str) -> bool:
    """Verify a trading token: signature valid AND not expired."""
    if not TRADE_PASSWORD or not token or "." not in token:
        return False
    try:
        exp_str, sig = token.split(".", 1)
        exp = int(exp_str)
    except (ValueError, AttributeError):
        return False
    if exp < int(datetime.now(timezone.utc).timestamp()):
        return False  # expired
    expected = hmac.new(TRADE_PASSWORD.encode(), exp_str.encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(sig, expected)


# ---------------------------------------------------------------------------
# Trading: preview + execute
# ---------------------------------------------------------------------------

class SweepPreviewRequest(BaseModel):
    ticker: str
    max_spend_cents: int    # max total spend in cents (e.g. 5000 = $50)
    max_price_cents: int    # highest price to buy at (e.g. 67 = 67¢)
    side: str = "yes"       # "yes" or "no"


class SweepExecuteRequest(BaseModel):
    ticker: str
    max_spend_cents: int
    max_price_cents: int
    side: str = "yes"
    trade_token: str


@app.post("/api/trade/preview")
async def trade_preview(req: SweepPreviewRequest):
    """Preview a sweep: show how many contracts at each level and total cost."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(
                f"{KALSHI_API_BASE}/markets/{req.ticker}/orderbook",
                headers={"accept": "application/json"},
            )
            if r.status_code != 200:
                return {"error": f"Orderbook fetch failed ({r.status_code})"}

            ob = r.json().get("orderbook_fp", r.json().get("orderbook", {}))

            # For buying YES: asks come from no_dollars (ask = 100 - no_price)
            if req.side == "yes":
                raw_asks = ob.get("no_dollars", [])
                levels = [
                    {"price": round((1 - float(p)) * 100), "size": int(float(s))}
                    for p, s in raw_asks
                ]
                levels.sort(key=lambda x: x["price"])  # cheapest first
            else:
                # For buying NO: asks come from yes_dollars (NO ask = 100 - YES bid)
                raw_bids = ob.get("yes_dollars", [])
                levels = [
                    {"price": 100 - round(float(p) * 100), "size": int(float(s))}
                    for p, s in raw_bids
                ]
                levels.sort(key=lambda x: x["price"])  # cheapest first

            # Sweep: buy from best ask up to max_price, within budget
            fills = []
            total_cost = 0
            total_contracts = 0
            remaining_budget = req.max_spend_cents

            for level in levels:
                if level["price"] > req.max_price_cents:
                    break

                # How many can we afford at this level?
                affordable = remaining_budget // level["price"] if level["price"] > 0 else 0
                take = min(affordable, level["size"])

                if take <= 0:
                    break

                cost = take * level["price"]
                fills.append({
                    "price": level["price"],
                    "contracts": take,
                    "available": level["size"],
                    "cost_cents": cost,
                })
                total_cost += cost
                total_contracts += take
                remaining_budget -= cost

            # Kalshi fee: ~2¢ per contract (capped at contract price or 1-price, whichever is less)
            total_fees = total_contracts * 2
            total_with_fees = total_cost + total_fees

            return {
                "ticker": req.ticker,
                "side": req.side,
                "fills": fills,
                "total_contracts": total_contracts,
                "total_cost_cents": total_cost,
                "total_cost_dollars": round(total_cost / 100, 2),
                "fees_cents": total_fees,
                "fees_dollars": round(total_fees / 100, 2),
                "total_with_fees_dollars": round(total_with_fees / 100, 2),
                "max_payout_dollars": round(total_contracts, 2),
                "potential_profit_dollars": round(total_contracts - total_with_fees / 100, 2),
            }
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/trade/execute")
async def trade_execute(req: SweepExecuteRequest):
    """Execute a sweep by placing limit orders at each price level."""
    if not _verify_trade_token(req.trade_token):
        return {"error": "Unauthorized", "ok": False}

    import httpx

    # First get the preview to know what to buy
    preview_req = SweepPreviewRequest(
        ticker=req.ticker,
        max_spend_cents=req.max_spend_cents,
        max_price_cents=req.max_price_cents,
        side=req.side,
    )
    preview = await trade_preview(preview_req)
    if preview.get("error"):
        return {"error": preview["error"], "ok": False}

    fills = preview.get("fills", [])
    if not fills:
        return {"error": "No contracts available at these prices", "ok": False}

    # The V2 schema's `side` is YES-leg only (bid = buy YES, ask = sell YES).
    # Kalshi's order-direction guide: "buy-no and sell-yes both produce long no",
    # so a NO buy at N¢ goes out as an ask on the YES leg at (100 - N)¢.
    if req.side not in ("yes", "no"):
        return {"error": f"side must be yes or no (got {req.side})", "ok": False}
    book_side = "bid" if req.side == "yes" else "ask"

    # Kalshi retired POST /portfolio/orders (HTTP 410 deprecated_v1_order_endpoint).
    # Orders now go to /portfolio/events/orders with dollar-string price + count.
    path = "/trade-api/v2/portfolio/events/orders"

    # One immediate-or-cancel order per price level — IOC fills what's available at
    # that price and cancels the rest (nothing left resting), keeping spend within budget.
    results = []
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for fill in fills:
                auth = _kalshi_auth_headers("POST", path)
                if not auth:
                    return {"error": "Kalshi auth not configured", "ok": False}
                auth["accept"] = "application/json"
                auth["content-type"] = "application/json"

                yes_price = fill["price"] if req.side == "yes" else 100 - fill["price"]
                order_body = {
                    "ticker": req.ticker,
                    "side": book_side,
                    "count": f"{fill['contracts']:.2f}",
                    "price": f"{yes_price / 100:.4f}",
                    "time_in_force": "immediate_or_cancel",
                    "self_trade_prevention_type": "taker_at_cross",
                    "client_order_id": str(uuid.uuid4()),
                }

                r = await client.post(
                    f"{KALSHI_API_BASE}/portfolio/events/orders",
                    headers=auth,
                    json=order_body,
                )

                order_result = {
                    "price": fill["price"],
                    "contracts": fill["contracts"],
                    "status_code": r.status_code,
                }
                if r.status_code in (200, 201):
                    body = r.json()
                    try:
                        order_result["filled"] = int(float(body.get("fill_count", 0)))
                    except (TypeError, ValueError):
                        order_result["filled"] = 0
                    order_result["order"] = body
                    order_result["ok"] = True
                else:
                    order_result["error"] = r.text
                    order_result["ok"] = False

                results.append(order_result)

    except Exception as e:
        return {"error": str(e), "ok": False, "partial_results": results}

    successful = sum(1 for r in results if r.get("ok"))
    filled_contracts = sum(r.get("filled", 0) for r in results if r.get("ok"))
    return {
        "ok": filled_contracts > 0,
        "orders": results,
        "summary": {
            "total_orders": len(results),
            "successful": successful,
            "failed": len(results) - successful,
            "total_contracts": filled_contracts,
            "total_cost_cents": sum(r["price"] * r.get("filled", 0) for r in results if r.get("ok")),
        }
    }


# ---------------------------------------------------------------------------
# Kalshi orderbook
# ---------------------------------------------------------------------------

@app.get("/api/kalshi/orderbook/{ticker}")
async def kalshi_orderbook(ticker: str):
    """Fetch full orderbook depth for a Kalshi market."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(
                f"{KALSHI_API_BASE}/markets/{ticker}/orderbook",
                headers={"accept": "application/json"},
            )
            if r.status_code != 200:
                return {"error": f"Kalshi returned {r.status_code}"}
            ob = r.json().get("orderbook_fp", r.json().get("orderbook", {}))

            # yes_dollars = bids (people wanting to buy yes)
            # no_dollars = asks (people wanting to buy no = sell yes)
            # Convert no_dollars to yes ask prices: ask = 1 - no_price
            yes_bids = [
                {"price": round(float(p) * 100), "size": int(float(s))}
                for p, s in ob.get("yes_dollars", [])
            ]
            yes_asks = [
                {"price": round((1 - float(p)) * 100), "size": int(float(s))}
                for p, s in ob.get("no_dollars", [])
            ]

            # Sort: bids descending, asks ascending
            yes_bids.sort(key=lambda x: x["price"], reverse=True)
            yes_asks.sort(key=lambda x: x["price"])

            return {
                "ticker": ticker,
                "bids": yes_bids,
                "asks": yes_asks,
                "best_bid": yes_bids[0] if yes_bids else None,
                "best_ask": yes_asks[0] if yes_asks else None,
            }
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/kalshi/game-tickers")
async def kalshi_game_tickers(home_team: str = "", away_team: str = ""):
    """Find both team tickers for a game. Returns {home: {ticker, abbr}, away: {ticker, abbr}}."""
    import httpx, re
    home_k = _kalshi_name(home_team)
    away_k = _kalshi_name(away_team)
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            seen, all_markets = set(), []
            for status in ("active", "open"):
                r = await client.get(
                    f"{KALSHI_API_BASE}/markets",
                    params={"series_ticker": "KXMLBGAME", "status": status, "limit": 200},
                    headers={"accept": "application/json"},
                )
                if r.status_code == 200:
                    for m in r.json().get("markets", []):
                        if m.get("ticker") and m["ticker"] not in seen:
                            seen.add(m["ticker"])
                            all_markets.append(m)

            # Find markets matching both teams
            matched = [
                m for m in all_markets
                if home_k and away_k
                and home_k in (m.get("title") or "").lower()
                and away_k in (m.get("title") or "").lower()
            ]

            # Group by event (game key) and pick the one with most volume
            from collections import defaultdict
            events = defaultdict(list)
            for m in matched:
                game_key = re.sub(r"-[A-Z]{2,4}$", "", m["ticker"])
                events[game_key].append(m)

            # Pick the game event with the most total volume
            best_event = None
            best_vol = -1
            for key, markets in events.items():
                vol = sum(_parse_volume(m) for m in markets)
                if vol > best_vol:
                    best_vol = vol
                    best_event = markets

            if not best_event or len(best_event) < 2:
                return {"error": "Could not find both team tickers"}

            # Determine which is home/away by subtitle
            result = {"game_key": re.sub(r"-[A-Z]{2,4}$", "", best_event[0]["ticker"])}
            for m in best_event:
                abbr = m["ticker"].split("-")[-1]
                sub = (m.get("yes_sub_title") or "").lower()
                yb = _parse_dollars(m.get("yes_bid_dollars"))
                ya = _parse_dollars(m.get("yes_ask_dollars"))
                lp = _parse_dollars(m.get("last_price_dollars"))
                info = {"ticker": m["ticker"], "abbr": abbr, "yes_bid": yb, "yes_ask": ya, "last_price": lp, "volume": _parse_volume(m)}
                if home_k in sub:
                    result["home"] = info
                elif away_k in sub:
                    result["away"] = info
                else:
                    # Fallback: assign by order
                    if "home" not in result:
                        result["home"] = info
                    else:
                        result["away"] = info

            return result
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Kalshi WebSocket proxy — streams real-time price to frontend
# ---------------------------------------------------------------------------

@app.websocket("/api/ws/kalshi")
async def kalshi_ws_proxy(websocket: WebSocket, ticker: str = "", game_key: str = "", cfb_game: str = "", mlb_game: str = "", nhl_game: str = ""):
    """Subscribe to both sides of a Kalshi game and stream price updates.

    Pass either:
      - ticker: a single market ticker (subscribes to that one)
      - game_key: the game event ticker (e.g. KXMLBGAME-26MAR261615TBSTL)
        → auto-finds both team tickers and subscribes to both
      - cfb_game: a college football game code (e.g. 26SEP12RICEND)
        → subscribes to every open market in /api/cfb/markets for that game
      - mlb_game: an MLB board game key (e.g. 26SEP151840CWSCLE)
        → subscribes to every open market in /api/mlb/board/markets for that game
      - nhl_game: an NHL board game code (e.g. 26SEP30NYITOR)
        → subscribes to every open market in /api/nhl/markets for that game
    """
    await websocket.accept()

    # Resolve tickers to subscribe to
    tickers = []
    ticker_team_map = {}  # ticker → team abbreviation (e.g. "TB", "STL")

    if game_key:
        # Find both tickers for this game from the market list
        import httpx
        async with httpx.AsyncClient(timeout=8.0) as client:
            for status in ("active", "open"):
                r = await client.get(
                    f"{KALSHI_API_BASE}/markets",
                    params={"series_ticker": "KXMLBGAME", "status": status, "limit": 200},
                    headers={"accept": "application/json"},
                )
                if r.status_code == 200:
                    for m in r.json().get("markets", []):
                        t = m.get("ticker", "")
                        if t.startswith(game_key + "-") and t not in ticker_team_map:
                            team = t.split("-")[-1]
                            tickers.append(t)
                            ticker_team_map[t] = team
    elif cfb_game:
        cfb_game = cfb_game.upper()
        if _CFB_GAME_RE.match(cfb_game):
            try:
                snap = await _cfb_snapshot(cfb_game)
            except Exception:
                snap = {}
            for g in snap.get("groups", []):
                for m in g["markets"]:
                    tickers.append(m["ticker"])
                    ticker_team_map[m["ticker"]] = m["ticker"]
    elif nhl_game:
        nhl_game = nhl_game.upper()
        if _NHL_GAME_RE.match(nhl_game):
            try:
                snap = await _nhl_snapshot(nhl_game)
            except Exception:
                snap = {}
            for g in snap.get("groups", []):
                for m in g["markets"]:
                    tickers.append(m["ticker"])
                    ticker_team_map[m["ticker"]] = m["ticker"]
    elif mlb_game:
        mlb_game = mlb_game.upper()
        if _MLB_KEY_RE.match(mlb_game):
            try:
                snap = await _mlb_snapshot(mlb_game)
            except Exception:
                snap = {}
            for g in snap.get("groups", []):
                for m in g["markets"]:
                    tickers.append(m["ticker"])
                    ticker_team_map[m["ticker"]] = m["ticker"]
    elif ticker:
        tickers = [ticker]
        ticker_team_map[ticker] = ticker.split("-")[-1]

    if not tickers:
        await websocket.send_json({"error": "no_tickers_found"})
        await websocket.close()
        return

    auth_headers = _kalshi_auth_headers("GET", "/trade-api/ws/v2")
    if not auth_headers:
        await websocket.send_json({"error": "kalshi_auth_not_configured"})
        await websocket.close()
        return

    stop = asyncio.Event()

    async def stream_from_kalshi():
        try:
            import websockets as ws_lib
            async with ws_lib.connect(KALSHI_WS_URL, additional_headers=auth_headers) as kws:
                # An NFL game has ~900 markets: subscribe in batches rather
                # than one very large command.
                for i in range(0, len(tickers), 200):
                    await kws.send(json.dumps({
                        "id": i // 200 + 1,
                        "cmd": "subscribe",
                        "params": {"channels": ["ticker"], "market_tickers": tickers[i:i + 200]},
                    }))
                announced = False
                while not stop.is_set():
                    try:
                        raw = await asyncio.wait_for(kws.recv(), timeout=30)
                    except asyncio.TimeoutError:
                        await kws.ping()
                        continue
                    data = json.loads(raw)
                    t = data.get("type")
                    if t == "subscribed":
                        if announced:
                            continue
                        announced = True
                        await websocket.send_json({
                            "status": "connected",
                            "tickers": tickers,
                            "teams": ticker_team_map,
                        })
                    elif t == "ticker":
                        d   = data.get("msg", {})
                        mt  = d.get("market_ticker", "")
                        team = ticker_team_map.get(mt, mt.split("-")[-1])
                        yb  = _parse_dollars(d.get("yes_bid_dollars"))
                        ya  = _parse_dollars(d.get("yes_ask_dollars"))
                        lp  = _parse_dollars(d.get("price_dollars"))
                        vol = d.get("volume_fp")
                        if yb > 0 or ya > 0 or lp > 0:
                            await websocket.send_json({
                                "type":       "price",
                                "team":       team,
                                "ticker":     mt,
                                "yes_bid":    yb,
                                "yes_ask":    ya,
                                "last_price": lp,
                                "volume":     int(float(vol)) if vol else None,
                            })
        except Exception as e:
            try:
                await websocket.send_json({"error": str(e)})
            except Exception:
                pass
        finally:
            stop.set()

    async def watch_disconnect():
        try:
            while not stop.is_set():
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
        except Exception:
            pass
        finally:
            stop.set()

    await asyncio.gather(stream_from_kalshi(), watch_disconnect())
    try:
        await websocket.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# HR Scanner — compare fair values to Kalshi HR props
# ---------------------------------------------------------------------------

class HRScanRequest(BaseModel):
    players: list  # [{name: str, fv: int (American odds)}, ...]
    margin: float = 20.0  # edge threshold percentage
    contracts: int = 10  # default contracts per order


def _american_to_cents(american: int) -> int:
    """Convert American odds to Kalshi cents (implied probability)."""
    if american > 0:
        prob = 100.0 / (american + 100.0)
    else:
        prob = abs(american) / (abs(american) + 100.0)
    return max(1, min(99, round(prob * 100)))


def _normalize_name(name: str) -> str:
    """Strip accents, punctuation, suffixes for matching."""
    import unicodedata
    # Remove accents: é->e, ñ->n, etc.
    nfkd = unicodedata.normalize("NFKD", name)
    ascii_name = "".join(c for c in nfkd if not unicodedata.combining(c))
    return (ascii_name.lower().strip()
            .replace(".", "")
            .replace("'", "")
            .replace("-", " ")
            .replace(" jr", "")
            .replace(" sr", "")
            .replace(" ii", "")
            .replace(" iii", "")
            .strip())


def _fuzzy_match_name(target: str, candidates: list) -> Optional[str]:
    """Match a player name loosely (handles Jr., accents, etc.)."""
    target_norm = _normalize_name(target)
    target_parts = target_norm.split()
    best_match = None
    best_score = 0
    for name in candidates:
        name_norm = _normalize_name(name)
        name_parts = name_norm.split()
        # Exact match
        if target_norm == name_norm:
            return name
        # Score: require last name match, bonus for first name
        target_last = target_parts[-1] if target_parts else ""
        name_last = name_parts[-1] if name_parts else ""
        if target_last != name_last:
            continue
        # Last name matches — score by total word overlap
        overlap = len(set(target_parts) & set(name_parts))
        if overlap > best_score:
            best_score = overlap
            best_match = name
    # Fallback: if no last-name match, try substring
    if not best_match:
        for name in candidates:
            name_norm = _normalize_name(name)
            if target_norm in name_norm or name_norm in target_norm:
                return name
    return best_match if best_score >= 1 else None


@app.post("/api/hr/scan")
async def hr_scan(req: HRScanRequest):
    """Scan Kalshi HR markets against fair values.

    Returns YES and NO opportunities with edge calculations.
    """
    import httpx

    markets = await _fetch_kalshi_series("KXMLBHR")

    # Filter to 1+ HR, active, today
    today_str = (datetime.now(timezone.utc) - timedelta(hours=4)).strftime("%y%b%d").upper()
    # e.g. "26APR22"
    hr1_today = [
        m for m in markets
        if m["ticker"].endswith("-1")
        and today_str in m["ticker"]
        and m.get("status") == "active"
    ]

    # Build name -> market lookup
    market_by_name = {}
    for m in hr1_today:
        title = m.get("title", "")
        name = title.replace(": 1+ home runs?", "").strip()
        market_by_name[name] = m

    results = []
    margin = req.margin / 100.0

    for p in req.players:
        player_name = p.get("name", "")
        fv_american = p.get("fv", 0)
        if not player_name or not fv_american:
            continue

        fv_cents = _american_to_cents(fv_american)
        fv_no_cents = 100 - fv_cents

        # Match to Kalshi market
        matched_name = _fuzzy_match_name(player_name, list(market_by_name.keys()))
        if not matched_name:
            results.append({
                "name": player_name,
                "fv_american": fv_american,
                "fv_cents": fv_cents,
                "matched": False,
            })
            continue

        m = market_by_name[matched_name]
        yes_bid = _parse_price(m, "yes_bid")
        yes_ask = _parse_price(m, "yes_ask")
        no_bid = _parse_price(m, "no_bid")
        no_ask = _parse_price(m, "no_ask")
        volume = int(float(m.get("volume_fp", 0) or 0))
        ticker = m["ticker"]

        # Edge calculations — margin applied to YES fair value
        # YES: buy if ask ≤ fv * (1 - margin)  (discount to fair)
        yes_cutoff = round(fv_cents * (1 - margin))
        yes_edge = round((fv_cents - yes_ask) / fv_cents * 100, 1) if fv_cents > 0 and yes_ask > 0 else 0
        yes_actionable = yes_ask <= yes_cutoff and yes_ask > 0

        # NO: buy if YES is inflated beyond fv * (1 + margin)
        # i.e. no_ask ≤ 100 - fv * (1 + margin)
        yes_inflated = round(fv_cents * (1 + margin))
        no_cutoff = 100 - yes_inflated
        no_edge = round((fv_no_cents - no_ask) / fv_no_cents * 100, 1) if fv_no_cents > 0 and no_ask > 0 else 0
        no_actionable = no_ask <= no_cutoff and no_ask > 0

        results.append({
            "name": matched_name,
            "fv_american": fv_american,
            "fv_cents": fv_cents,
            "matched": True,
            "ticker": ticker,
            "yes_bid": yes_bid,
            "yes_ask": yes_ask,
            "no_bid": no_bid,
            "no_ask": no_ask,
            "volume": volume,
            "yes_edge": yes_edge,
            "yes_cutoff": yes_cutoff,
            "yes_actionable": yes_actionable,
            "no_edge": no_edge,
            "no_cutoff": no_cutoff,
            "no_actionable": no_actionable,
        })

    # Sort: actionable first, then by absolute edge
    results.sort(key=lambda r: (
        -(1 if r.get("yes_actionable") or r.get("no_actionable") else 0),
        -abs(r.get("yes_edge", 0) if r.get("yes_actionable") else r.get("no_edge", 0)),
    ))

    return {"results": results, "margin": req.margin, "today": today_str}


class HROrderRequest(BaseModel):
    ticker: str
    side: str  # "yes" or "no"
    price: int  # cents
    contracts: int = 10


@app.post("/api/hr/order")
async def hr_order(req: HROrderRequest):
    """Post a limit order on a Kalshi HR market."""
    import httpx
    path = "/trade-api/v2/portfolio/orders"
    auth = _kalshi_auth_headers("POST", path)
    if not auth:
        return {"error": "Kalshi auth not configured", "ok": False}
    auth["accept"] = "application/json"
    auth["content-type"] = "application/json"

    order_body = {
        "action": "buy",
        "side": req.side,
        "ticker": req.ticker,
        "type": "limit",
        "count": req.contracts,
        "yes_price": req.price if req.side == "yes" else (100 - req.price),
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(
                f"{KALSHI_API_BASE}/portfolio/orders",
                headers=auth,
                json=order_body,
            )
            if r.status_code in (200, 201):
                order = r.json().get("order", r.json())
                return {"ok": True, "order": order}
            else:
                return {"ok": False, "error": r.text, "status": r.status_code}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/hr/cancel-game")
async def hr_cancel_game(game_key: str):
    """Cancel all open HR orders for a specific game (e.g. 'BALKC')."""
    import httpx
    path = "/trade-api/v2/portfolio/orders"
    auth = _kalshi_auth_headers("GET", path)
    if not auth:
        return {"error": "Kalshi auth not configured", "ok": False}
    auth["accept"] = "application/json"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Get open orders
            r = await client.get(
                f"{KALSHI_API_BASE}/portfolio/orders",
                headers=auth,
                params={"status": "resting"},
            )
            if r.status_code != 200:
                return {"ok": False, "error": f"Failed to fetch orders: {r.text}"}

            orders = r.json().get("orders", [])
            game_orders = [o for o in orders if game_key.upper() in o.get("ticker", "").upper() and "KXMLBHR" in o.get("ticker", "")]

            cancelled = 0
            for order in game_orders:
                order_id = order.get("order_id")
                if not order_id:
                    continue
                cancel_path = f"/trade-api/v2/portfolio/orders/{order_id}"
                cancel_auth = _kalshi_auth_headers("DELETE", cancel_path)
                cancel_auth["accept"] = "application/json"
                cr = await client.delete(
                    f"{KALSHI_API_BASE}/portfolio/orders/{order_id}",
                    headers=cancel_auth,
                )
                if cr.status_code in (200, 204):
                    cancelled += 1

            return {"ok": True, "cancelled": cancelled, "total_found": len(game_orders)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# College football game board: every Kalshi market for one game
# ---------------------------------------------------------------------------

# Kalshi spreads one CFB game over ~20 series (moneyline, spread, totals,
# half/quarter lines, first TD, ...) whose event tickers share a suffix:
# KXNCAAFSPREAD-26SEP12RICEND, KXNCAAF1QTOTAL-26SEP12RICEND, ... There's no
# "every event for this game" endpoint and /markets ignores comma-separated
# event_tickers, so we probe each NCAAF series once (cached) to learn which
# carry the game, then re-read only those events for each snapshot. Prices
# between snapshots stream over /api/ws/kalshi?cfb_game=...
CFB_DEFAULT_GAME = "26DEC06SFNYG"  # San Francisco @ NY Giants, 2026-12-06
# The board was built for college football and now points at an NFL game.
# Kalshi names both the same way; only the series prefix differs.
_CFB_PREFIX = "KXNFL"                 # college: "KXNCAAF"
_CFB_SERIES_PREFIXES = ("KXNFL",)     # college: ("KXNCAAF", "KXCFB")
_CFB_GAME_RE = re.compile(r"^[0-9A-Z]{6,30}$")
_CFB_SERIES_TTL = 900.0
_CFB_SNAPSHOT_TTL = 10.0
_cfb_series_cache = {}     # game -> {"at": float, "series": {series_ticker: title}}
_cfb_snapshot_cache = {}   # game -> {"at": float, "data": dict}
_cfb_lock = asyncio.Lock()

# Display order by series suffix (after the prefix); unknown series sort last.
_CFB_GROUP_ORDER = [
    "GAME", "SPREAD", "TOTAL", "TEAMTOTAL", "TEAMTD", "FIRSTTDTEAM", "FTTS", "OT", "TIE", "WINMARGIN", "BOTH",
    "1H", "1HWINNER", "1HSPREAD", "1HTOTAL", "1HTEAMTOTAL", "1HFT",
    "2H", "2HSPREAD", "2HTOTAL",
    "1Q", "1QSPREAD", "1QTOTAL", "1QBTTS", "2Q", "2QSPREAD", "2QTOTAL", "2QBTTS",
    "3Q", "3QSPREAD", "3QTOTAL", "3QBTTS", "4Q", "4QSPREAD", "4QTOTAL", "4QBTTS",
]


async def _cfb_get(client, url: str, params: Optional[dict] = None):
    """GET with a short back-off on Kalshi's 429s (public reads are rate limited)."""
    for attempt in range(4):
        r = await client.get(url, params=params)
        if r.status_code != 429:
            return r
        await asyncio.sleep(0.5 * (attempt + 1))
    return r


async def _cfb_find_series(client, game: str) -> dict:
    """Which NCAAF series have an event for this game -> {series_ticker: title}."""
    cached = _cfb_series_cache.get(game)
    if cached and time.time() - cached["at"] < _CFB_SERIES_TTL:
        return cached["series"]
    r = await _cfb_get(client, f"{KALSHI_API_BASE}/series", {"category": "Sports"})
    r.raise_for_status()
    candidates = {
        s["ticker"]: s.get("title") or s["ticker"]
        for s in r.json().get("series", [])
        if s.get("ticker", "").startswith(_CFB_SERIES_PREFIXES)
    }
    found, unsure = {}, 0
    sem = asyncio.Semaphore(6)

    async def probe(series: str):
        nonlocal unsure
        async with sem:
            rr = await _cfb_get(client, f"{KALSHI_API_BASE}/events/{series}-{game}")
        if rr.status_code == 200:
            found[series] = candidates[series]
        elif rr.status_code != 404:
            unsure += 1

    await asyncio.gather(*(probe(s) for s in candidates))
    if found:
        # A probe that never got a real answer may have hidden a series:
        # retry discovery in a minute instead of pinning it for 15.
        at = time.time() - (_CFB_SERIES_TTL - 60 if unsure else 0)
        _cfb_series_cache[game] = {"at": at, "series": found}
    return found


def _cfb_market(m: dict) -> dict:
    """Normalize one Kalshi market to whole-cent prices for both sides."""
    yb = _parse_dollars(m.get("yes_bid_dollars"))
    ya = _parse_dollars(m.get("yes_ask_dollars"))
    # Kalshi reports an empty side as bid 0 / ask 1.00.
    yes_bid = round(yb * 100) if yb > 0 else None
    yes_ask = round(ya * 100) if 0 < ya < 1 else None

    def _size(key):
        try:
            return int(float(m.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    last = round(_parse_dollars(m.get("last_price_dollars")) * 100)
    return {
        "ticker": m.get("ticker"),
        "label": m.get("yes_sub_title") or m.get("title") or m.get("ticker"),
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        # Buying NO lifts a YES bid; selling NO hits a YES ask.
        "no_bid": 100 - yes_ask if yes_ask is not None else None,
        "no_ask": 100 - yes_bid if yes_bid is not None else None,
        "yes_bid_size": _size("yes_bid_size_fp"),
        "yes_ask_size": _size("yes_ask_size_fp"),
        "last": last or None,
        "volume": _parse_volume(m),
        "strike": m.get("floor_strike"),
        "status": m.get("status"),
    }


def _cfb_market_sort_key(m: dict):
    # Ladders sort by team (ND34 -> "ND") then line, so each side reads in order.
    suffix = (m["ticker"] or "").rsplit("-", 1)[-1]
    return (re.sub(r"\d+$", "", suffix), m["strike"] or 0, m["ticker"])


async def _cfb_snapshot(game: str) -> dict:
    async with _cfb_lock:
        cached = _cfb_snapshot_cache.get(game)
        if cached and time.time() - cached["at"] < _CFB_SNAPSHOT_TTL:
            return cached["data"]
        import httpx
        async with httpx.AsyncClient(timeout=15.0, headers={"accept": "application/json"}) as client:
            series = await _cfb_find_series(client, game)
            sem = asyncio.Semaphore(6)

            async def load(s: str):
                async with sem:
                    r = await _cfb_get(
                        client, f"{KALSHI_API_BASE}/events/{s}-{game}",
                        {"with_nested_markets": "true"},
                    )
                if r.status_code != 200:
                    return s, None, []
                body = r.json()
                ev = body.get("event") or {}
                return s, ev, body.get("markets") or ev.get("markets") or []

            results = await asyncio.gather(*(load(s) for s in series))

        # A failed event read keeps its previous group rather than vanishing.
        prev = {g["series"]: g for g in (cached["data"]["groups"] if cached else [])}
        title, groups = None, []
        for s, ev, markets in results:
            if ev is None:
                if s in prev:
                    groups.append(prev[s])
                continue
            if s == _CFB_PREFIX + "GAME" or title is None:
                title = (ev.get("title") or "").split(":")[0] or title
            live = [_cfb_market(m) for m in markets if m.get("status") in ("active", "open")]
            if not live:
                continue
            live.sort(key=_cfb_market_sort_key)
            short = s[len(_CFB_PREFIX):] if s.startswith(_CFB_PREFIX) else s
            name = "Moneyline" if short == "GAME" else re.sub(r"^(College|Pro) Football\s+", "", series[s])
            groups.append({"series": s, "event_ticker": f"{s}-{game}", "title": name, "markets": live})

        def rank(g):
            short = g["series"][len(_CFB_PREFIX):] if g["series"].startswith(_CFB_PREFIX) else g["series"]
            return _CFB_GROUP_ORDER.index(short) if short in _CFB_GROUP_ORDER else len(_CFB_GROUP_ORDER)

        groups.sort(key=lambda g: (rank(g), g["title"]))
        data = {
            "game": game,
            "title": title or game,
            "groups": groups,
            "market_count": sum(len(g["markets"]) for g in groups),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        _cfb_snapshot_cache[game] = {"at": time.time(), "data": data}
        return data


@app.on_event("startup")
async def _cfb_warm():
    """Series discovery takes a few seconds; do it before the first page load."""
    if not feature_on("cfb"):
        return
    async def go():
        try:
            await _cfb_snapshot(CFB_DEFAULT_GAME)
        except Exception:
            pass
    asyncio.create_task(go())


@app.get("/api/cfb/markets")
async def cfb_markets(game: str = CFB_DEFAULT_GAME):
    """Every open Kalshi market for one CFB game, grouped by market type."""
    game = game.upper()
    if not _CFB_GAME_RE.match(game):
        return {"error": "bad game code", "groups": []}
    try:
        return await _cfb_snapshot(game)
    except Exception as e:
        return {"error": str(e), "groups": []}


class CfbPositionsRequest(BaseModel):
    trade_token: str
    game: str = CFB_DEFAULT_GAME


@app.post("/api/cfb/positions")
async def cfb_positions(req: CfbPositionsRequest):
    """Your Kalshi positions on this game's markets: ticker -> signed count
    (positive = YES, negative = NO). Gated by the trade token — account data."""
    if not _verify_trade_token(req.trade_token):
        return {"ok": False, "error": "Unauthorized"}
    game = req.game.upper()
    if not _CFB_GAME_RE.match(game):
        return {"ok": False, "error": "bad game code"}
    return await _kalshi_positions_for_game(game)


async def _kalshi_positions_for_game(game: str) -> dict:
    """Signed positions on every market whose ticker carries this game key."""
    import httpx
    path = "/trade-api/v2/portfolio/positions"
    out, cursor = {}, None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for _ in range(10):
                auth = _kalshi_auth_headers("GET", path)
                if not auth:
                    return {"ok": False, "error": "Kalshi auth not configured"}
                params = {"limit": 1000, "count_filter": "position"}
                if cursor:
                    params["cursor"] = cursor
                r = await client.get(
                    f"{KALSHI_API_BASE}/portfolio/positions",
                    headers={**auth, "accept": "application/json"}, params=params,
                )
                if r.status_code != 200:
                    return {"ok": False, "error": r.text, "status_code": r.status_code}
                body = r.json()
                for p in body.get("market_positions", []):
                    t = p.get("ticker") or ""
                    if f"-{game}-" not in t and not t.endswith(f"-{game}"):
                        continue
                    try:
                        n = int(float(p.get("position_fp") or 0))
                    except (TypeError, ValueError):
                        n = 0
                    if n:
                        out[t] = {
                            "position": n,
                            "exposure": _parse_dollars(p.get("market_exposure_dollars")),
                            "realized_pnl": _parse_dollars(p.get("realized_pnl_dollars")),
                        }
                cursor = body.get("cursor")
                if not cursor:
                    break
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "positions": out}


# ---------------------------------------------------------------------------
# College football: live game state (ESPN) + multi-market sweeps
# ---------------------------------------------------------------------------

ESPN_CFB_API = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"
CFB_DEFAULT_ESPN_EVENT = "401873095"   # San Francisco @ NY Giants, 2026-12-06
_CFB_STATE_TTL = 4.0
_cfb_state_cache = {}      # espn event id -> {"at": float, "data": dict}


def _cfb_int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


@app.get("/api/cfb/state")
async def cfb_state(event: str = CFB_DEFAULT_ESPN_EVENT):
    """Live score, clock, per-quarter points and TD counts from ESPN's public feed."""
    if not event.isdigit():
        return {"error": "bad event id"}
    cached = _cfb_state_cache.get(event)
    if cached and time.time() - cached["at"] < _CFB_STATE_TTL:
        return cached["data"]
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{ESPN_CFB_API}/summary", params={"event": event})
            r.raise_for_status()
            summary = r.json()
            comp = summary["header"]["competitions"][0]
            # The scoreboard carries the live clock, down & distance and
            # possession; the summary carries the scoring plays. ESPN files
            # games under their US-Eastern date.
            kick = datetime.fromisoformat(comp["date"].replace("Z", "+00:00"))
            day = (kick - timedelta(hours=5)).strftime("%Y%m%d")
            sb = await client.get(
                f"{ESPN_CFB_API}/scoreboard",
                params={"dates": day, "limit": 300},
            )
            ev = None
            if sb.status_code == 200:
                ev = next((e for e in sb.json().get("events", []) if e.get("id") == event), None)
    except Exception as e:
        if cached:
            return {**cached["data"], "stale": True}
        return {"error": str(e)}

    live = ev["competitions"][0] if ev else comp
    status = live.get("status") or comp.get("status") or {}
    stype = status.get("type") or {}

    id_abbr, teams = {}, []
    for c in live.get("competitors", []):
        t = c.get("team") or {}
        abbr = (t.get("abbreviation") or "").upper()
        id_abbr[str(t.get("id") or c.get("id"))] = abbr
        teams.append({
            "abbr": abbr,
            "name": t.get("location") or t.get("shortDisplayName") or abbr,
            "home_away": c.get("homeAway"),
            "score": _cfb_int(c.get("score")),
            "lines": [_cfb_int(l.get("value", l.get("displayValue"))) for l in c.get("linescores") or []],
        })
    teams.sort(key=lambda t: t["home_away"] != "away")   # away first, like a scorebug

    # Kalshi's TD markets count every touchdown (offense, defense, special teams).
    tds = {t["abbr"]: 0 for t in teams}
    first_td, last = None, None
    for p in summary.get("scoringPlays") or []:
        team = p.get("team") or {}
        abbr = (team.get("abbreviation") or id_abbr.get(str(team.get("id")), "")).upper()
        if "touchdown" in ((p.get("type") or {}).get("text") or "").lower():
            tds[abbr] = tds.get(abbr, 0) + 1
            first_td = first_td or abbr
        last = {
            "team": abbr,
            "text": p.get("text") or (p.get("type") or {}).get("text"),
            "period": (p.get("period") or {}).get("number"),
            "clock": (p.get("clock") or {}).get("displayValue"),
        }

    sit = live.get("situation") if ev else None
    situation = None
    if sit and stype.get("state") == "in":
        situation = {
            "down_distance": sit.get("downDistanceText") or sit.get("shortDownDistanceText"),
            "possession": id_abbr.get(str(sit.get("possession"))),
            "red_zone": bool(sit.get("isRedZone")),
        }

    data = {
        "event": event,
        "state": stype.get("state"),          # pre | in | post
        "status": stype.get("name"),          # STATUS_IN_PROGRESS, STATUS_HALFTIME, ...
        "detail": stype.get("shortDetail") or stype.get("detail"),
        "period": _cfb_int(status.get("period")),
        "clock": status.get("displayClock"),
        "teams": teams,
        "tds": tds,
        "first_td": first_td,
        "last_score": last,
        "situation": situation,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    _cfb_state_cache[event] = {"at": time.time(), "data": data}
    return data


# Player box score for the prop markets. ESPN's summary carries every player's
# running line (yards, catches, attempts, TDs) and updates a few seconds after
# each play is ruled; OddsBlaze has odds only, no stat feed.
_CFB_PLAYERS_TTL = 3.0
_cfb_players_cache = {}    # espn event id -> {"at": float, "data": dict}
_CFB_STAT_KEYS = {
    "passing": {"passingYards": "passYds", "passingTouchdowns": "passTds", "interceptions": "passInt"},
    "rushing": {"rushingAttempts": "rushAtt", "rushingYards": "rushYds", "rushingTouchdowns": "rushTds"},
    "receiving": {"receptions": "rec", "receivingYards": "recYds", "receivingTouchdowns": "recTds",
                  "longReception": "longRec"},
    "kickReturns": {"kickReturnTouchdowns": "retTds"},
    "puntReturns": {"puntReturnTouchdowns": "retTds"},
    "defensive": {"defensiveTouchdowns": "defTds"},
}


def _cfb_players_from_summary(summary: dict) -> list:
    players = {}
    for team in (summary.get("boxscore") or {}).get("players") or []:
        abbr = ((team.get("team") or {}).get("abbreviation") or "").upper()
        for cat in team.get("statistics") or []:
            wanted = _CFB_STAT_KEYS.get(cat.get("name"))
            if not wanted:
                continue
            keys = cat.get("keys") or []
            for a in cat.get("athletes") or []:
                ath = a.get("athlete") or {}
                pid = str(ath.get("id") or ath.get("displayName"))
                row = players.setdefault(pid, {"name": ath.get("displayName") or "", "team": abbr})
                for k, v in zip(keys, a.get("stats") or []):
                    if k == "completions/passingAttempts" and "/" in str(v):
                        comp, att = str(v).split("/", 1)
                        row["passComp"], row["passAtt"] = _cfb_int(comp), _cfb_int(att)
                    elif k in wanted:
                        row[wanted[k]] = row.get(wanted[k], 0) + _cfb_int(v)
    return list(players.values())


@app.get("/api/cfb/players")
async def cfb_players(event: str = CFB_DEFAULT_ESPN_EVENT):
    """Every player's running stat line for the game, from ESPN's public feed."""
    if not event.isdigit():
        return {"error": "bad event id", "players": []}
    cached = _cfb_players_cache.get(event)
    if cached and time.time() - cached["at"] < _CFB_PLAYERS_TTL:
        return cached["data"]
    import httpx
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(f"{ESPN_CFB_API}/summary", params={"event": event})
            r.raise_for_status()
            summary = r.json()
    except Exception as e:
        # No stale fallback: the board must not call a line passed off old numbers.
        return {"error": str(e), "players": []}
    comp = ((summary.get("header") or {}).get("competitions") or [{}])[0]
    stype = (comp.get("status") or {}).get("type") or {}
    data = {
        "event": event,
        "state": stype.get("state"),          # pre | in | post
        "detail": stype.get("shortDetail") or stype.get("detail"),
        "players": _cfb_players_from_summary(summary),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    _cfb_players_cache[event] = {"at": time.time(), "data": data}
    return data


# A sweep buys one side of many markets at once: the cheapest asks across all of
# them first, each at or under one max price, until the budget runs out. Every
# order is immediate-or-cancel, so nothing rests on the book afterwards.
_CFB_SWEEP_MAX_LEGS = 60
_CFB_SWEEP_MAX_BUDGET_CENTS = 100_000   # $1,000 per sweep: a guard against typos
_CFB_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{2,80}$")
_cfb_book_cache = {}       # ticker -> {"at": float, "book": dict}


class CfbSweepLeg(BaseModel):
    ticker: str
    side: str                # "yes" | "no"


class CfbSweepRequest(BaseModel):
    legs: list[CfbSweepLeg]
    max_price_cents: int
    budget_cents: int
    trade_token: str = ""


def _kalshi_fee_cents(count: int, price_cents: int) -> int:
    """Kalshi taker fee: 7% x contracts x P x (1 - P), rounded up to the cent."""
    import math
    p = price_cents / 100
    return math.ceil(count * 0.07 * p * (1 - p) * 100 - 1e-9)


def _book_asks(book: dict, side: str) -> list:
    """(price_cents, size) asks for buying `side`, cheapest first. A YES ask is a
    NO bid seen from the other side (100 - price), and vice versa."""
    raw = book.get("no_dollars" if side == "yes" else "yes_dollars") or []
    return sorted((100 - round(float(p) * 100), int(float(s))) for p, s in raw)


async def _cfb_books(tickers: list, max_age: float) -> dict:
    """Order books by ticker; max_age=0 always refetches."""
    import httpx
    out, need, now = {}, [], time.time()
    for t in tickers:
        c = _cfb_book_cache.get(t)
        if c and now - c["at"] < max_age:
            out[t] = c["book"]
        else:
            need.append(t)
    if need:
        sem = asyncio.Semaphore(6)
        async with httpx.AsyncClient(timeout=8.0, headers={"accept": "application/json"}) as client:
            async def one(t: str):
                async with sem:
                    r = await _cfb_get(client, f"{KALSHI_API_BASE}/markets/{t}/orderbook")
                if r.status_code == 200:
                    body = r.json()
                    book = body.get("orderbook_fp", body.get("orderbook", {})) or {}
                    _cfb_book_cache[t] = {"at": time.time(), "book": book}
                    out[t] = book
            await asyncio.gather(*(one(t) for t in need))
    return out


def _cfb_sweep_error(req: CfbSweepRequest) -> Optional[str]:
    if not req.legs:
        return "no markets selected"
    if len(req.legs) > _CFB_SWEEP_MAX_LEGS:
        return f"at most {_CFB_SWEEP_MAX_LEGS} markets per sweep"
    if not 1 <= req.max_price_cents <= 99:
        return "max price must be 1-99¢"
    if not 0 < req.budget_cents <= _CFB_SWEEP_MAX_BUDGET_CENTS:
        return f"budget must be between $0 and ${_CFB_SWEEP_MAX_BUDGET_CENTS // 100}"
    seen = set()
    for leg in req.legs:
        if leg.side not in ("yes", "no") or not _CFB_TICKER_RE.match(leg.ticker):
            return f"bad market {leg.ticker}:{leg.side}"
        if leg.ticker in seen:
            return f"{leg.ticker} is in the sweep twice"
        seen.add(leg.ticker)
    return None


def _cfb_plan(req: CfbSweepRequest, books: dict) -> dict:
    """Spend the budget on the cheapest asks across every leg, up to the max price."""
    ladder = []
    for i, leg in enumerate(req.legs):
        for price, size in _book_asks(books.get(leg.ticker) or {}, leg.side):
            if price > req.max_price_cents:
                break
            if price > 0 and size > 0:
                ladder.append((price, i, size))
    ladder.sort()
    left = req.budget_cents
    legs = [{"ticker": l.ticker, "side": l.side, "fills": [], "contracts": 0, "cost_cents": 0}
            for l in req.legs]
    for price, i, size in ladder:
        n = min(size, left // price)
        if n <= 0:
            break           # sorted by price, so nothing later is affordable either
        leg = legs[i]
        leg["fills"].append({"price": price, "contracts": n})
        leg["contracts"] += n
        leg["cost_cents"] += n * price
        left -= n * price
    legs = [l for l in legs if l["contracts"]]
    contracts = sum(l["contracts"] for l in legs)
    cost = sum(l["cost_cents"] for l in legs)
    fee = sum(_kalshi_fee_cents(f["contracts"], f["price"]) for l in legs for f in l["fills"])
    return {
        "legs": legs,
        "missing_books": [l.ticker for l in req.legs if l.ticker not in books],
        "total_contracts": contracts,
        "total_cost_cents": cost,
        "fee_cents": fee,
        "payout_cents": contracts * 100,
        "budget_left_cents": left,
    }


async def _kalshi_ioc_buy(client, ticker: str, side: str, price_cents: int, count: int) -> dict:
    """One immediate-or-cancel buy of `side` at up to price_cents. V2 orders are
    YES-leg only: a NO buy at N¢ is an ask at (100 - N)¢ (see trade_execute)."""
    path = "/trade-api/v2/portfolio/events/orders"
    result = {"price": price_cents, "contracts": count, "filled": 0}
    auth = _kalshi_auth_headers("POST", path)
    if not auth:
        return {**result, "ok": False, "error": "Kalshi auth not configured"}
    yes_price = price_cents if side == "yes" else 100 - price_cents
    body = {
        "ticker": ticker,
        "side": "bid" if side == "yes" else "ask",
        "count": f"{count:.2f}",
        "price": f"{yes_price / 100:.4f}",
        "time_in_force": "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
        "client_order_id": str(uuid.uuid4()),
    }
    try:
        r = await client.post(
            f"{KALSHI_API_BASE}/portfolio/events/orders",
            headers={**auth, "accept": "application/json", "content-type": "application/json"},
            json=body,
        )
    except Exception as e:
        return {**result, "ok": False, "error": str(e)}
    if r.status_code not in (200, 201):
        return {**result, "ok": False, "error": r.text, "status_code": r.status_code}
    return {**result, "ok": True, "filled": _cfb_int(r.json().get("fill_count"))}


@app.post("/api/sweep/preview")
@app.post("/api/cfb/sweep/preview")
async def cfb_sweep_preview(req: CfbSweepRequest):
    """What a sweep would buy right now, from the live books."""
    err = _cfb_sweep_error(req)
    if err:
        return {"error": err}
    books = await _cfb_books([l.ticker for l in req.legs], max_age=2.0)
    return _cfb_plan(req, books)


@app.post("/api/sweep/execute")
@app.post("/api/cfb/sweep/execute")
async def cfb_sweep_execute(req: CfbSweepRequest):
    """Re-plan from fresh books, then send the IOC orders (legs in parallel)."""
    if not _verify_trade_token(req.trade_token):
        return {"ok": False, "error": "Unauthorized"}
    err = _cfb_sweep_error(req)
    if err:
        return {"ok": False, "error": err}
    books = await _cfb_books([l.ticker for l in req.legs], max_age=0)   # never trade off a cached book
    plan = _cfb_plan(req, books)
    if not plan["legs"]:
        return {"ok": False, "error": "Nothing fills at these prices", "plan": plan}

    import httpx
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=10.0) as client:
        async def run_leg(leg: dict) -> dict:
            orders = []
            async with sem:
                for f in leg["fills"]:
                    orders.append(await _kalshi_ioc_buy(client, leg["ticker"], leg["side"], f["price"], f["contracts"]))
            return {
                "ticker": leg["ticker"], "side": leg["side"], "planned": leg["contracts"],
                "filled": sum(o["filled"] for o in orders),
                # Upper bound: an IOC can fill below its limit, never above.
                "cost_cents": sum(o["price"] * o["filled"] for o in orders),
                "orders": orders,
            }
        results = await asyncio.gather(*(run_leg(l) for l in plan["legs"]))

    orders = [o for r in results for o in r["orders"]]
    filled = sum(r["filled"] for r in results)
    return {
        "ok": filled > 0,
        "legs": results,
        "summary": {
            "filled": filled,
            "planned": plan["total_contracts"],
            "cost_cents": sum(r["cost_cents"] for r in results),
            "legs_filled": sum(1 for r in results if r["filled"]),
            "orders": len(orders),
            "failed": sum(1 for o in orders if not o["ok"]),
            "errors": [o["error"][:200] for o in orders if not o["ok"]][:3],
        },
    }


# ---------------------------------------------------------------------------
# NHL game board (Leafs): every Kalshi market for one game, hand-scored
# ---------------------------------------------------------------------------
# Same shape as the CFB board: Kalshi has no "all events for a game" call, so
# each NHL series is probed for {series}-{game}. Game codes are yyMONdd plus
# the away and home team codes, e.g. 26SEP30NYITOR. Player props (goalscorer,
# saves, points) are deliberately left off the board.
NHL_TEAM = "NYR"
_NHL_SHORT_CODES = ("LA", "NJ", "SJ", "TB")   # Kalshi's two-letter team codes


def _nhl_teams(game: str):
    """(away, home) from a game code. Codes are 2 or 3 letters: 26DEC07NJNYR."""
    rest = game[7:]
    n = 2 if len(rest) == 4 or (len(rest) == 5 and rest[:2] in _NHL_SHORT_CODES) else 3
    return rest[:n], rest[n:]


_NHL_GAME_RE = re.compile(r"^\d{2}[A-Z]{3}\d{2}[A-Z]{4,8}$")
NHL_BOARD_SERIES = [
    ("KXNHLGAME", "Moneyline"), ("KXNHLSPREAD", "Puck line"), ("KXNHLTOTAL", "Total goals"),
    ("KXNHLTEAMTOTAL", "Team totals"), ("KXNHLOT", "Overtime"), ("KXNHLOVERTIME", "Overtime"),
    ("KXNHL2OT", "Double overtime"), ("KXNHLF10G", "Goal in first 10 min"),
    ("KXNHL1P", "1st period winner"), ("KXNHL1PSPREAD", "1st period spread"), ("KXNHL1PTOTAL", "1st period total"), ("KXNHL1PBTTS", "1st period both score"),
    ("KXNHL2P", "2nd period winner"), ("KXNHL2PSPREAD", "2nd period spread"), ("KXNHL2PTOTAL", "2nd period total"), ("KXNHL2PBTTS", "2nd period both score"),
    ("KXNHL3P", "3rd period winner"), ("KXNHL3PSPREAD", "3rd period spread"), ("KXNHL3PTOTAL", "3rd period total"), ("KXNHL3PBTTS", "3rd period both score"),
]
_NHL_SERIES_TITLE = dict(NHL_BOARD_SERIES)
_NHL_SERIES_ORDER = {s: i for i, (s, _) in enumerate(NHL_BOARD_SERIES)}
_NHL_SERIES_TTL = 900.0
_NHL_SNAPSHOT_TTL = 10.0
_NHL_GAMES_TTL = 120.0
_nhl_series_cache = {}     # game -> {"at": float, "series": [tickers]}
_nhl_snapshot_cache = {}   # game -> {"at": float, "data": dict}
_nhl_games_cache = {"at": 0.0, "games": [], "team": None}
_nhl_lock = asyncio.Lock()


async def _nhl_find_series(client, game: str) -> list:
    """Which board series have an event for this game."""
    cached = _nhl_series_cache.get(game)
    if cached and time.time() - cached["at"] < _NHL_SERIES_TTL:
        return cached["series"]
    found, unsure = [], 0
    sem = asyncio.Semaphore(6)

    async def probe(series: str):
        nonlocal unsure
        async with sem:
            rr = await _cfb_get(client, f"{KALSHI_API_BASE}/events/{series}-{game}")
        if rr.status_code == 200:
            found.append(series)
        elif rr.status_code != 404:
            unsure += 1

    await asyncio.gather(*(probe(s) for s, _ in NHL_BOARD_SERIES))
    found.sort(key=lambda s: _NHL_SERIES_ORDER[s])
    if found:
        at = time.time() - (_NHL_SERIES_TTL - 60 if unsure else 0)
        _nhl_series_cache[game] = {"at": at, "series": found}
    return found


async def _nhl_snapshot(game: str) -> dict:
    async with _nhl_lock:
        cached = _nhl_snapshot_cache.get(game)
        if cached and time.time() - cached["at"] < _NHL_SNAPSHOT_TTL:
            return cached["data"]
        import httpx
        async with httpx.AsyncClient(timeout=15.0, headers={"accept": "application/json"}) as client:
            series = await _nhl_find_series(client, game)
            sem = asyncio.Semaphore(6)

            async def load(s: str):
                async with sem:
                    r = await _cfb_get(client, f"{KALSHI_API_BASE}/events/{s}-{game}", {"with_nested_markets": "true"})
                if r.status_code != 200:
                    return s, None, []
                body = r.json()
                ev = body.get("event") or {}
                return s, ev, body.get("markets") or ev.get("markets") or []

            results = await asyncio.gather(*(load(s) for s in series))

        prev = {g["series"]: g for g in (cached["data"]["groups"] if cached else [])}
        title, groups = None, []
        for s, ev, markets in results:
            if ev is None:
                if s in prev:
                    groups.append(prev[s])
                continue
            if s == "KXNHLGAME" or title is None:
                title = (ev.get("title") or "").split(":")[0] or title
            live = [_cfb_market(m) for m in markets if m.get("status") in ("active", "open")]
            if not live:
                continue
            live.sort(key=_cfb_market_sort_key)
            groups.append({"series": s, "event_ticker": f"{s}-{game}", "title": _NHL_SERIES_TITLE.get(s, s), "markets": live})
        groups.sort(key=lambda g: _NHL_SERIES_ORDER.get(g["series"], 99))
        data = {
            "game": game,
            "title": title or game,
            "away": _nhl_teams(game)[0], "home": _nhl_teams(game)[1],
            "groups": groups,
            "market_count": sum(len(g["markets"]) for g in groups),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        _nhl_snapshot_cache[game] = {"at": time.time(), "data": data}
        return data


def _nhl_code_date(code: str):
    """26SEP30NYITOR -> date(2026, 9, 30) or None."""
    try:
        return datetime(2000 + int(code[:2]), _MLB_MONTHS[code[2:5]], int(code[5:7])).date()
    except (ValueError, KeyError):
        return None


@app.get("/api/nhl/games")
async def nhl_games(team: str = NHL_TEAM):
    """Upcoming Kalshi NHL games for one team (open moneyline events), soonest first."""
    team = team.upper()
    now = time.time()
    if now - _nhl_games_cache["at"] > _NHL_GAMES_TTL or _nhl_games_cache.get("team") != team:
        import httpx
        games = []
        try:
            async with httpx.AsyncClient(timeout=15.0, headers={"accept": "application/json"}) as client:
                cursor = None
                for _ in range(5):
                    params = {"series_ticker": "KXNHLGAME", "status": "open", "limit": 200}
                    if cursor:
                        params["cursor"] = cursor
                    r = await _cfb_get(client, f"{KALSHI_API_BASE}/events", params)
                    if r.status_code != 200:
                        # Rate limited (the football warm-up bursts at startup):
                        # answer with what we had and try again next call.
                        return {"error": f"Kalshi {r.status_code}", "team": team, "games": _nhl_games_cache["games"] if _nhl_games_cache.get("team") == team else []}
                    body = r.json()
                    for ev in body.get("events", []):
                        code = ev.get("event_ticker", "").split("-")[-1]
                        if not _NHL_GAME_RE.match(code):
                            continue
                        away, home = _nhl_teams(code)
                        if team not in (away, home):
                            continue
                        d = _nhl_code_date(code)
                        games.append({"code": code, "title": ev.get("title") or code, "date": d.isoformat() if d else None, "away": away, "home": home})
                    cursor = body.get("cursor")
                    if not cursor:
                        break
        except Exception as e:
            return {"error": str(e), "games": _nhl_games_cache["games"]}
        games.sort(key=lambda g: g["date"] or "9999")
        _nhl_games_cache.update({"at": now, "games": games, "team": team})
    try:
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        today = datetime.now(timezone.utc).date().isoformat()
    return {"team": team, "today": today, "games": _nhl_games_cache["games"]}


@app.get("/api/nhl/markets")
async def nhl_markets(game: str):
    """Every open Kalshi market for one NHL game, grouped by market type."""
    game = game.upper()
    if not _NHL_GAME_RE.match(game):
        return {"error": "bad game code", "groups": []}
    try:
        return await _nhl_snapshot(game)
    except Exception as e:
        return {"error": str(e), "groups": []}


class NhlPositionsRequest(BaseModel):
    trade_token: str
    game: str


@app.post("/api/nhl/positions")
async def nhl_positions(req: NhlPositionsRequest):
    """Signed Kalshi positions on this game's markets. Gated by the trade token."""
    if not _verify_trade_token(req.trade_token):
        return {"ok": False, "error": "Unauthorized"}
    game = req.game.upper()
    if not _NHL_GAME_RE.match(game):
        return {"ok": False, "error": "bad game code"}
    return await _kalshi_positions_for_game(game)


# ---------------------------------------------------------------------------
# MLB game board: every Kalshi game / segment / inning market for one game
# ---------------------------------------------------------------------------

# Unlike CFB, one /markets?series_ticker= call per series returns every game
# at once (a dozen series, ~2k markets), so the board sweeps the series list
# on a short cache and slices out one game. Event tickers share a game key:
# KXMLBSPREAD-26SEP151840CWSCLE-CLE6, KXMLBINNINGWIN-26SEP151840CWSCLE-9-CLE
# (yyMONdd, ET start HHMM, away code, home code[, inning]). Player props are
# deliberately left out. Kalshi closes each inning's markets about a minute
# after the inning ends, and segment markets (F3/F5/F7, RFI) when they settle.
MLB_BOARD_SERIES = [
    ("KXMLBGAME", "Moneyline"),
    ("KXMLBSPREAD", "Run line"),
    ("KXMLBTOTAL", "Game total"),
    ("KXMLBTEAMTOTAL", "Team totals"),
    ("KXMLBEXTRAS", "Extra innings"),
    ("KXMLBF3", "First 3 innings"),
    ("KXMLBF5", "First 5 innings"),
    ("KXMLBF5SPREAD", "First 5 spread"),
    ("KXMLBF5TOTAL", "First 5 total"),
    ("KXMLBF7", "First 7 innings"),
    ("KXMLBRFI", "1st inning"),
    ("KXMLBINNINGWIN", "Inning winner"),
    ("KXMLBINNINGTOTAL", "Inning runs"),
]
_MLB_SERIES_TITLE = dict(MLB_BOARD_SERIES)
_MLB_INNING_KINDS = ("RFI", "INNINGWIN", "INNINGTOTAL")
_MLB_KIND_ORDER = {"INNINGWIN": 0, "RFI": 1, "INNINGTOTAL": 1}
_MLB_KEY_RE = re.compile(r"^(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})([A-Z]+)$")
_MLB_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
_MLB_MARKETS_TTL = 20.0
_MLB_STATE_TTL = 3.0
_MLB_SCHEDULE_TTL = 120.0
_mlb_markets_cache = {"at": 0.0, "by_game": {}, "games": {}}
_mlb_markets_lock = asyncio.Lock()
_mlb_state_cache = {}       # game_pk -> {"at": float, "data": dict}
_mlb_schedule_cache = {}    # yyyy-mm-dd -> {"at": float, "games": list}


def _mlb_ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _mlb_key_parts(key: str) -> Optional[dict]:
    """26SEP151840CWSCLE -> ET date, UTC start, concatenated team codes."""
    mm = _MLB_KEY_RE.match(key)
    if not mm or mm.group(2) not in _MLB_MONTHS:
        return None
    yy, mon, dd, hh, mi, teams = mm.groups()
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
    except Exception:
        tz = timezone(timedelta(hours=-4))
    try:
        start = datetime(2000 + int(yy), _MLB_MONTHS[mon], int(dd), int(hh), int(mi), tzinfo=tz)
    except ValueError:
        return None
    return {"date": start.strftime("%Y-%m-%d"), "start": start.astimezone(timezone.utc), "teams": teams}


def _mlb_parse_ticker(ticker: str) -> Optional[dict]:
    """KXMLBINNINGWIN-26SEP161507DETTOR-9-TOR -> kind, game key, inning, suffix."""
    parts = ticker.split("-")
    if len(parts) < 2 or not parts[0].startswith("KXMLB"):
        return None
    kind, key = parts[0][len("KXMLB"):], parts[1]
    inning, suffix = None, None
    if kind in ("INNINGWIN", "INNINGTOTAL"):
        if len(parts) < 3 or not parts[2].isdigit():
            return None
        inning, suffix = int(parts[2]), (parts[3] if len(parts) > 3 else None)
    elif kind == "RFI":
        inning = 1
    else:
        suffix = parts[2] if len(parts) > 2 else None
    return {"kind": kind, "key": key, "inning": inning, "suffix": suffix}


async def _mlb_markets() -> dict:
    """Every open market in MLB_BOARD_SERIES, grouped by game key, plus the
    games index built from the moneyline markets (team codes and names)."""
    async with _mlb_markets_lock:
        if time.time() - _mlb_markets_cache["at"] < _MLB_MARKETS_TTL:
            return _mlb_markets_cache
        import httpx
        sem = asyncio.Semaphore(4)

        async def load(series: str) -> tuple:
            out, cursor = [], None
            async with sem:
                for _ in range(6):
                    params = {"series_ticker": series, "status": "open", "limit": 1000}
                    if cursor:
                        params["cursor"] = cursor
                    r = await _cfb_get(client, f"{KALSHI_API_BASE}/markets", params)
                    if r.status_code != 200:
                        return series, None
                    body = r.json()
                    out.extend(body.get("markets") or [])
                    cursor = body.get("cursor")
                    if not cursor:
                        break
            return series, out

        async with httpx.AsyncClient(timeout=15.0, headers={"accept": "application/json"}) as client:
            results = await asyncio.gather(*(load(s) for s, _ in MLB_BOARD_SERIES))

        prev = _mlb_markets_cache
        by_game, games = {}, {}
        for series, markets in results:
            if markets is None:
                # A failed series read keeps its previous markets rather than vanishing.
                markets = [m for ms in prev["by_game"].values() for m in ms if m.get("ticker", "").startswith(series + "-")]
            for m in markets:
                p = _mlb_parse_ticker(m.get("ticker") or "")
                if not p or not _MLB_KEY_RE.match(p["key"]):
                    continue
                by_game.setdefault(p["key"], []).append(m)
                if p["kind"] == "GAME" and p["suffix"]:
                    name = re.sub(r"\s+wins$", "", m.get("title") or "").strip() or p["suffix"]
                    games.setdefault(p["key"], {})[p["suffix"]] = name

        index = {}
        for key, codes in games.items():
            parts = _mlb_key_parts(key)
            if not parts or len(codes) != 2:
                continue
            away = next((c for c in codes if parts["teams"].startswith(c) and parts["teams"] == c + next(o for o in codes if o != c)), None)
            if not away:
                continue
            home = next(c for c in codes if c != away)
            index[key] = {
                "key": key,
                "date": parts["date"],
                "start": parts["start"].isoformat(),
                "away": {"code": away, "name": codes[away]},
                "home": {"code": home, "name": codes[home]},
                "title": f"{codes[away]} @ {codes[home]}",
                "market_count": len(by_game.get(key, [])),
            }
        _mlb_markets_cache.update({"at": time.time(), "by_game": by_game, "games": index})
        return _mlb_markets_cache


async def _mlb_schedule(date: str) -> list:
    cached = _mlb_schedule_cache.get(date)
    if cached and time.time() - cached["at"] < _MLB_SCHEDULE_TTL:
        return cached["games"]
    import httpx
    games = []
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{MLB_API}/schedule", params={"sportId": 1, "date": date})
        if r.status_code == 200:
            for d in r.json().get("dates", []):
                for g in d.get("games", []):
                    games.append({
                        "game_pk": g["gamePk"],
                        "away": g["teams"]["away"]["team"]["name"],
                        "home": g["teams"]["home"]["team"]["name"],
                        "game_date": g.get("gameDate") or "",
                        "status": (g.get("status") or {}).get("abstractGameState"),
                        "detail": (g.get("status") or {}).get("detailedState"),
                    })
    _mlb_schedule_cache[date] = {"at": time.time(), "games": games}
    return games


def _mlb_names_match(kalshi_name: str, mlb_name: str) -> bool:
    k, frag = kalshi_name.lower().strip(), _kalshi_name(mlb_name)
    return bool(k) and bool(frag) and (k.startswith(frag) or frag.startswith(k))


async def _mlb_match_game(info: dict) -> Optional[dict]:
    """The MLB StatsAPI game behind a Kalshi game (doubleheaders: nearest start)."""
    sched = await _mlb_schedule(info["date"])
    hits = [g for g in sched
            if _mlb_names_match(info["away"]["name"], g["away"]) and _mlb_names_match(info["home"]["name"], g["home"])]
    if not hits:
        return None
    if len(hits) == 1:
        return hits[0]
    start = datetime.fromisoformat(info["start"])

    def gap(g):
        try:
            return abs((datetime.fromisoformat(g["game_date"].replace("Z", "+00:00")) - start).total_seconds())
        except ValueError:
            return float("inf")
    return min(hits, key=gap)


def _mlb_board_market(m: dict, p: dict, codes: set) -> dict:
    out = _cfb_market(m)
    team = re.sub(r"\d+$", "", p["suffix"] or "")
    out["kind"] = p["kind"]
    out["inning"] = p["inning"]
    out["team"] = team if team in codes else ("TIE" if team == "TIE" else None)
    if p["kind"] == "RFI":
        out["strike"] = 0.5      # listed as ">= 1 run"; treated as an over-0.5 inning total
    return out


async def _mlb_snapshot(key: str) -> dict:
    cache = await _mlb_markets()
    info = cache["games"].get(key)
    if not info:
        return {"game": key, "error": "no open Kalshi markets for this game", "groups": []}
    codes = {info["away"]["code"], info["home"]["code"]}
    team_rank = {info["away"]["code"]: 0, info["home"]["code"]: 1, "TIE": 2}
    groups = {}
    for m in cache["by_game"].get(key, []):
        p = _mlb_parse_ticker(m["ticker"])
        if p["kind"] in _MLB_INNING_KINDS:
            gkey, title, inning = f"INNING{p['inning']}", f"{_mlb_ordinal(p['inning'])} inning", p["inning"]
        else:
            gkey, title, inning = m["ticker"].split("-")[0], _MLB_SERIES_TITLE.get(m["ticker"].split("-")[0], p["kind"]), None
        g = groups.setdefault(gkey, {"series": gkey, "title": title, "inning": inning, "markets": []})
        g["markets"].append(_mlb_board_market(m, p, codes))

    def rank(g):
        if g["inning"] is not None:
            return (100 + g["inning"], "")
        order = [s for s, _ in MLB_BOARD_SERIES]
        return (order.index(g["series"]) if g["series"] in order else 99, g["series"])

    out = sorted(groups.values(), key=rank)
    for g in out:
        g["markets"].sort(key=lambda m: (_MLB_KIND_ORDER.get(m["kind"], 0), team_rank.get(m["team"], 3), m["strike"] or 0, m["ticker"]))
    return {
        **info,
        "game": key,
        "groups": out,
        "market_count": sum(len(g["markets"]) for g in out),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


async def _mlb_state(game_pk: int) -> dict:
    """Live linescore from the MLB feed, in the shape the lock rules read."""
    cached = _mlb_state_cache.get(game_pk)
    if cached and time.time() - cached["at"] < _MLB_STATE_TTL:
        return cached["data"]
    import httpx
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"https://statsapi.mlb.com/api/v1.1/game/{game_pk}/feed/live")
    if r.status_code != 200:
        return {"error": "Game feed unavailable", "status": "pre"}
    data = r.json()
    gd, ls = data.get("gameData", {}), data.get("liveData", {}).get("linescore", {})
    st = gd.get("status", {})
    abstract = st.get("abstractGameState", "Preview")
    status = "post" if abstract == "Final" else "in" if abstract == "Live" else "pre"
    half = {"Top": "top", "Middle": "mid", "Bottom": "bot", "End": "end"}.get(ls.get("inningState") or "", "top")
    innings = []
    for i in ls.get("innings") or []:
        innings.append({
            "n": _cfb_int(i.get("num")),
            "away": _cfb_int((i.get("away") or {}).get("runs")),
            "home": _cfb_int((i.get("home") or {}).get("runs")),
        })
    teams = ls.get("teams") or {}
    out = {
        "game_pk": game_pk,
        "status": status,
        "detail": st.get("detailedState"),
        "inning": _cfb_int(ls.get("currentInning")) or (len(innings) or 1),
        "half": half,
        "outs": _cfb_int(ls.get("outs")),
        "runs": {"away": _cfb_int((teams.get("away") or {}).get("runs")), "home": _cfb_int((teams.get("home") or {}).get("runs"))},
        "innings": innings,
        "scheduled_innings": _cfb_int(ls.get("scheduledInnings")) or 9,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    _mlb_state_cache[game_pk] = {"at": time.time(), "data": out}
    return out


@app.on_event("startup")
async def _mlb_board_warm():
    if not feature_on("board"):
        return
    async def go():
        try:
            await _mlb_markets()
        except Exception:
            pass
    asyncio.create_task(go())


@app.get("/api/mlb/board/games")
async def mlb_board_games():
    """Every MLB game with open Kalshi markets, with its MLB StatsAPI game when matched."""
    try:
        cache = await _mlb_markets()
        games = sorted(cache["games"].values(), key=lambda g: (g["start"], g["key"]))
        matches = await asyncio.gather(*(_mlb_match_game(g) for g in games))
        out = []
        for g, m in zip(games, matches):
            out.append({**g, "game_pk": m["game_pk"] if m else None,
                        "mlb_status": m["status"] if m else None, "mlb_detail": m["detail"] if m else None})
        return {"games": out, "fetched_at": datetime.now(timezone.utc).isoformat()}
    except Exception as e:
        return {"games": [], "error": str(e)}


@app.get("/api/mlb/board/markets")
async def mlb_board_markets(game: str):
    """Every open Kalshi market for one MLB game, grouped by type / inning."""
    game = game.upper()
    if not _MLB_KEY_RE.match(game):
        return {"error": "bad game key", "groups": []}
    try:
        return await _mlb_snapshot(game)
    except Exception as e:
        return {"error": str(e), "groups": []}


@app.get("/api/mlb/board/state")
async def mlb_board_state(game: str):
    """Live linescore for one Kalshi game key (via the matched MLB game)."""
    game = game.upper()
    if not _MLB_KEY_RE.match(game):
        return {"error": "bad game key", "status": "pre"}
    try:
        cache = await _mlb_markets()
        info = cache["games"].get(game)
        if not info:
            return {"error": "unknown game", "status": "pre"}
        m = await _mlb_match_game(info)
        if not m:
            return {"error": "no MLB game matched", "status": "pre"}
        state = await _mlb_state(m["game_pk"])
        return {**state, "teams": {"away": info["away"]["code"], "home": info["home"]["code"]}}
    except Exception as e:
        return {"error": str(e), "status": "pre"}


class MlbPositionsRequest(BaseModel):
    trade_token: str
    game: str


@app.post("/api/mlb/positions")
async def mlb_positions(req: MlbPositionsRequest):
    if not _verify_trade_token(req.trade_token):
        return {"ok": False, "error": "Unauthorized"}
    game = req.game.upper()
    if not _MLB_KEY_RE.match(game):
        return {"ok": False, "error": "bad game key"}
    return await _kalshi_positions_for_game(game)


# ---------------------------------------------------------------------------
# NFL Mock Draft Consensus
# ---------------------------------------------------------------------------

MOCK_DRAFTS = {
    "Jeremiah": {1:"Fernando Mendoza",2:"David Bailey",3:"Arvell Reese",4:"Sonny Styles",5:"Jeremiyah Love",6:"Spencer Fano",7:"Jordyn Tyson",8:"Francis Mauigoa",9:"Mansoor Delane",10:"Carnell Tate",11:"Rueben Bain Jr.",12:"Caleb Downs",13:"Makai Lemon",14:"Kenyon Sadiq",15:"Kadyn Proctor",16:"Omar Cooper Jr.",17:"Monroe Freeling",18:"Colton Hood",19:"Dillon Thieneman",20:"Malachi Lawrence",21:"Blake Miller",22:"Olaivavega Ioane",23:"Akheem Mesidor",24:"KC Concepcion",25:"Keldric Faulk",26:"Ty Simpson",27:"Denzel Boston",28:"Max Iheanachor",29:"Treydan Stukes",30:"Caleb Lomu",31:"Chris Johnson",32:"Peter Woods"},
    "Reuter": {1:"Fernando Mendoza",2:"Arvell Reese",3:"David Bailey",4:"Jeremiyah Love",5:"Francis Mauigoa",6:"Monroe Freeling",7:"Mansoor Delane",8:"Rueben Bain Jr.",9:"Kadyn Proctor",10:"Caleb Downs",11:"Carnell Tate",12:"Sonny Styles",13:"Spencer Fano",14:"Caleb Banks",15:"Akheem Mesidor",16:"Ty Simpson",17:"Makai Lemon",18:"Colton Hood",19:"Kenyon Sadiq",20:"Jordyn Tyson",21:"Olaivavega Ioane",22:"Jermod McCoy",23:"Omar Cooper Jr.",24:"Chris Johnson",25:"Keldric Faulk",26:"KC Concepcion",27:"Caleb Lomu",28:"Blake Miller",29:"Kayden McDonald",30:"Dillon Thieneman",31:"Eli Stowers",32:"R Mason Thomas"},
    "Breer": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Arvell Reese",5:"Carnell Tate",6:"Spencer Fano",7:"Sonny Styles",8:"Mansoor Delane",9:"Jordyn Tyson",10:"Caleb Downs",11:"Rueben Bain Jr.",12:"Dillon Thieneman",13:"Makai Lemon",14:"Francis Mauigoa",15:"Akheem Mesidor",16:"Omar Cooper Jr.",17:"Kadyn Proctor",18:"Kenyon Sadiq",19:"Monroe Freeling",20:"Keldric Faulk",21:"Olaivavega Ioane",22:"Caleb Banks",23:"Caleb Lomu",24:"KC Concepcion",25:"Zion Young",26:"Cashius Howell",27:"Malachi Lawrence",28:"Max Iheanachor",29:"Colton Hood",30:"Denzel Boston",31:"Blake Miller",32:"Chris Johnson"},
    "SportsTalk": {1:"Fernando Mendoza",2:"Arvell Reese",3:"Jeremiyah Love",4:"David Bailey",5:"Jordyn Tyson",6:"Francis Mauigoa",7:"Sonny Styles",8:"Rueben Bain Jr.",9:"Spencer Fano",10:"Kadyn Proctor",11:"Mansoor Delane",12:"Caleb Downs",13:"Monroe Freeling",14:"Carnell Tate",15:"Olaivavega Ioane",16:"Kenyon Sadiq",17:"Makai Lemon",18:"Peter Woods",19:"Dillon Thieneman",20:"T.J. Parker",21:"KC Concepcion",22:"Akheem Mesidor",23:"Blake Miller",24:"Omar Cooper Jr.",25:"Keldric Faulk",26:"Ty Simpson",27:"Denzel Boston",28:"Kayden McDonald",29:"Chris Johnson",30:"Colton Hood",31:"Max Iheanachor",32:"Cashius Howell"},
    "MockDraftDB": {1:"Fernando Mendoza",2:"Arvell Reese",3:"David Bailey",4:"Jeremiyah Love",5:"Sonny Styles",6:"Francis Mauigoa",7:"Caleb Downs",8:"Carnell Tate",9:"Rueben Bain Jr.",10:"Jordyn Tyson",11:"Kenyon Sadiq",12:"Mansoor Delane",13:"Spencer Fano",14:"Olaivavega Ioane",15:"Jermod McCoy",16:"Makai Lemon",17:"Monroe Freeling",18:"Dillon Thieneman",19:"Omar Cooper Jr.",20:"CJ Allen",21:"Caleb Lomu",22:"Peter Woods",23:"Keldric Faulk",24:"Denzel Boston",25:"Emmanuel McNeil-Warren",26:"Akheem Mesidor",27:"Max Iheanachor",28:"Kayden McDonald",29:"Avieon Terrell",30:"KC Concepcion",31:"Kadyn Proctor",32:"Chris Johnson"},
    "YahooFinal": {1:"Fernando Mendoza",2:"David Bailey",3:"Arvell Reese",4:"Sonny Styles",5:"Caleb Downs",6:"Carnell Tate",7:"Jeremiyah Love",8:"Rueben Bain Jr.",9:"Francis Mauigoa",10:"Keldric Faulk",11:"Mansoor Delane",12:"Jermod McCoy",13:"Denzel Boston",14:"Spencer Fano",15:"Monroe Freeling",16:"Jordyn Tyson",17:"Max Iheanachor",18:"Kayden McDonald",19:"Dillon Thieneman",20:"Akheem Mesidor",21:"Olaivavega Ioane",22:"Peter Woods",23:"Kenyon Sadiq",24:"Kadyn Proctor",25:"Caleb Lomu",26:"CJ Allen",27:"Blake Miller",28:"Chase Bisontis",29:"KC Concepcion",30:"Makai Lemon",31:"TJ Parker",32:"Avieon Terrell"},
    "Takeaways": {1:"Fernando Mendoza",2:"David Bailey",3:"Arvell Reese",4:"Jeremiyah Love",5:"Sonny Styles",6:"Spencer Fano",7:"Carnell Tate",8:"Mansoor Delane",9:"Rueben Bain Jr.",10:"Jordyn Tyson",11:"Francis Mauigoa",12:"Caleb Downs",13:"Makai Lemon",14:"Olaivavega Ioane",15:"Kadyn Proctor",16:"Omar Cooper Jr.",17:"Monroe Freeling",18:"Dillon Thieneman",19:"Kenyon Sadiq",20:"Keldric Faulk",21:"Caleb Lomu",22:"Peter Woods",23:"Akheem Mesidor",24:"Denzel Boston",25:"Blake Miller",26:"Emmanuel McNeil-Warren",27:"KC Concepcion",28:"Max Iheanachor",29:"Jermod McCoy",30:"Colton Hood",31:"Malachi Lawrence",32:"Ty Simpson"},
    "Draftwire": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Arvell Reese",5:"Sonny Styles",6:"Carnell Tate",7:"Caleb Downs",8:"Rueben Bain Jr.",9:"Spencer Fano",10:"Makai Lemon",11:"Francis Mauigoa",12:"Mansoor Delane",13:"Kenyon Sadiq",14:"Olaivavega Ioane",15:"Keldric Faulk",16:"Jordyn Tyson",17:"Monroe Freeling",18:"Dillon Thieneman",19:"Kadyn Proctor",20:"Akheem Mesidor",21:"Omar Cooper Jr.",22:"Peter Woods",23:"Blake Miller",24:"Max Iheanachor",25:"TJ Parker",26:"Kayden McDonald",27:"Caleb Lomu",28:"Emmanuel Pregnon",29:"Jermod McCoy",30:"Colton Hood",31:"Zion Young",32:"KC Concepcion"},
    "Mock10": {1:"Fernando Mendoza",2:"Arvell Reese",3:"Jeremiyah Love",4:"David Bailey",5:"Caleb Downs",6:"Spencer Fano",7:"Sonny Styles",8:"Carnell Tate",9:"Mansoor Delane",10:"Jordyn Tyson",11:"Francis Mauigoa",12:"Rueben Bain Jr.",13:"Kenyon Sadiq",14:"Olaivavega Ioane",15:"Monroe Freeling",16:"Makai Lemon",17:"Kadyn Proctor",18:"Dillon Thieneman",19:"Omar Cooper Jr.",20:"Jermod McCoy",21:"Malachi Lawrence",22:"TJ Parker",23:"Max Iheanachor",24:"Denzel Boston",25:"Peter Woods",26:"Keldric Faulk",27:"KC Concepcion",28:"Kayden McDonald",29:"Blake Miller",30:"Chris Johnson",31:"Akheem Mesidor",32:"Colton Hood"},
    "USAToday": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Arvell Reese",5:"Jordyn Tyson",6:"Kadyn Proctor",7:"Sonny Styles",8:"Carnell Tate",9:"Rueben Bain Jr.",10:"Caleb Downs",11:"Spencer Fano",12:"Mansoor Delane",13:"Kenyon Sadiq",14:"Olaivavega Ioane",15:"Akheem Mesidor",16:"Omar Cooper Jr.",17:"Keldric Faulk",18:"Kayden McDonald",19:"Francis Mauigoa",20:"Dillon Thieneman",21:"Makai Lemon",22:"Peter Woods",23:"Monroe Freeling",24:"Denzel Boston",25:"Emmanuel McNeil-Warren",26:"CJ Allen",27:"Max Iheanachor",28:"Blake Miller",29:"Colton Hood",30:"Jermod McCoy",31:"Caleb Lomu",32:"Chris Johnson"},
    "SBNation": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Sonny Styles",5:"Caleb Downs",6:"Arvell Reese",7:"Rueben Bain Jr.",8:"Carnell Tate",9:"Mansoor Delane",10:"Francis Mauigoa",11:"Jordyn Tyson",12:"Spencer Fano",13:"Makai Lemon",14:"Olaivavega Ioane",15:"Akheem Mesidor",16:"Omar Cooper Jr.",17:"Monroe Freeling",18:"Dillon Thieneman",19:"KC Concepcion",20:"Denzel Boston",21:"Kadyn Proctor",22:"Chase Bisontis",23:"Blake Miller",24:"Ty Simpson",25:"Kayden McDonald",26:"Keldric Faulk",27:"Jermod McCoy",28:"Caleb Lomu",29:"Kenyon Sadiq",30:"Chris Johnson",31:"Zion Young",32:"Colton Hood"},
    "CBS_Prisco": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Arvell Reese",5:"Sonny Styles",6:"Kadyn Proctor",7:"Jordyn Tyson",8:"Carnell Tate",9:"Rueben Bain Jr.",10:"Caleb Downs",11:"Spencer Fano",12:"Mansoor Delane",13:"Makai Lemon",14:"Olaivavega Ioane",15:"Akheem Mesidor",16:"Omar Cooper Jr.",17:"Francis Mauigoa",18:"Peter Woods",19:"Kenyon Sadiq",20:"Malachi Lawrence",21:"Dillon Thieneman",22:"TJ Parker",23:"Keldric Faulk",24:"Denzel Boston",25:"Monroe Freeling",26:"R Mason Thomas",27:"Caleb Lomu",28:"Keylan Rutledge",29:"Treydan Stukes",30:"Colton Hood",31:"Max Iheanachor",32:"Jadarian Price"},
    "FantasyLife": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Arvell Reese",5:"Sonny Styles",6:"Spencer Fano",7:"Carnell Tate",8:"Jordyn Tyson",9:"Francis Mauigoa",10:"Caleb Downs",11:"Mansoor Delane",12:"Rueben Bain Jr.",13:"Makai Lemon",14:"Olaivavega Ioane",15:"Keldric Faulk",16:"Omar Cooper Jr.",17:"Kadyn Proctor",18:"Dillon Thieneman",19:"Kenyon Sadiq",20:"Jermod McCoy",21:"Monroe Freeling",22:"Peter Woods",23:"Blake Miller",24:"KC Concepcion",25:"Akheem Mesidor",26:"Kayden McDonald",27:"Caleb Lomu",28:"Max Iheanachor",29:"Colton Hood",30:"Denzel Boston",31:"TJ Parker",32:"Chris Johnson"},
    "TheAthletic": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Arvell Reese",5:"Jordyn Tyson",6:"Spencer Fano",7:"Carnell Tate",8:"Sonny Styles",9:"Mansoor Delane",10:"Caleb Downs",11:"Rueben Bain Jr.",12:"Dillon Thieneman",13:"Francis Mauigoa",14:"Olaivavega Ioane",15:"Akheem Mesidor",16:"Makai Lemon",17:"Kadyn Proctor",18:"Colton Hood",19:"Kenyon Sadiq",20:"Malachi Lawrence",21:"Monroe Freeling",22:"Keldric Faulk",23:"Omar Cooper Jr.",24:"KC Concepcion",25:"TJ Parker",26:"Emmanuel McNeil-Warren",27:"Denzel Boston",28:"Blake Miller",29:"Caleb Lomu",30:"Jermod McCoy",31:"Max Iheanachor",32:"Chris Johnson"},
    "NFLcom_Final": {1:"Fernando Mendoza",2:"David Bailey",3:"Arvell Reese",4:"Jeremiyah Love",5:"Sonny Styles",6:"Francis Mauigoa",7:"Carnell Tate",8:"Jordyn Tyson",9:"Rueben Bain Jr.",10:"Caleb Downs",11:"Mansoor Delane",12:"Dillon Thieneman",13:"Makai Lemon",14:"Olaivavega Ioane",15:"Akheem Mesidor",16:"Omar Cooper Jr.",17:"Spencer Fano",18:"Jermod McCoy",19:"Kenyon Sadiq",20:"Keldric Faulk",21:"Monroe Freeling",22:"Kayden McDonald",23:"Kadyn Proctor",24:"KC Concepcion",25:"Caleb Lomu",26:"Emmanuel McNeil-Warren",27:"Blake Miller",28:"Max Iheanachor",29:"Colton Hood",30:"Denzel Boston",31:"TJ Parker",32:"Chris Johnson"},
    "Zierlein": {1:"Fernando Mendoza",2:"Arvell Reese",3:"Jeremiyah Love",4:"David Bailey",5:"Jordyn Tyson",6:"Spencer Fano",7:"Sonny Styles",8:"Carnell Tate",9:"Mansoor Delane",10:"Caleb Downs",11:"Francis Mauigoa",12:"Rueben Bain Jr.",13:"Kenyon Sadiq",14:"Olaivavega Ioane",15:"Kadyn Proctor",16:"Monroe Freeling",17:"Blake Miller",18:"Dillon Thieneman",19:"Makai Lemon",20:"Colton Hood",21:"Malachi Lawrence",22:"Akheem Mesidor",23:"Omar Cooper Jr.",24:"Denzel Boston",25:"TJ Parker",26:"Jacob Rodriguez",27:"KC Concepcion",28:"Caleb Lomu",29:"Ty Simpson",30:"Keldric Faulk",31:"Max Iheanachor",32:"Chris Johnson"},
    "Brooks": {1:"Fernando Mendoza",2:"David Bailey",3:"Arvell Reese",4:"Sonny Styles",5:"Jeremiyah Love",6:"Carnell Tate",7:"Caleb Downs",8:"Rueben Bain Jr.",9:"Francis Mauigoa",10:"Jordyn Tyson",11:"Mansoor Delane",12:"Dillon Thieneman",13:"Monroe Freeling",14:"Spencer Fano",15:"Olaivavega Ioane",16:"Jermod McCoy",17:"Kadyn Proctor",18:"Peter Woods",19:"Kenyon Sadiq",20:"Colton Hood",21:"Emmanuel McNeil-Warren",22:"TJ Parker",24:"Caleb Lomu",25:"Akheem Mesidor",26:"Keldric Faulk",27:"Denzel Boston",28:"Chase Bisontis",29:"Avieon Terrell",30:"Emmanuel Pregnon",32:"Jadarian Price"},
    "247Sports": {1:"Fernando Mendoza",2:"David Bailey",3:"Arvell Reese",4:"Jeremiyah Love",5:"Caleb Downs",6:"Francis Mauigoa",7:"Sonny Styles",8:"Carnell Tate",9:"Mansoor Delane",10:"Jordyn Tyson",11:"Rueben Bain Jr.",12:"Jermod McCoy",13:"Spencer Fano",14:"Olaivavega Ioane",15:"Kenyon Sadiq",16:"Makai Lemon",17:"Kadyn Proctor",18:"Dillon Thieneman",19:"Monroe Freeling",20:"Akheem Mesidor",21:"Blake Miller",22:"Colton Hood",23:"CJ Allen",24:"Omar Cooper Jr.",25:"Emmanuel McNeil-Warren",26:"KC Concepcion",27:"Caleb Lomu",28:"Max Iheanachor",29:"Keldric Faulk",30:"Kayden McDonald",31:"Ty Simpson",32:"Treydan Stukes"},
    "ESPN_Yates": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Sonny Styles",5:"Arvell Reese",6:"Monroe Freeling",7:"Carnell Tate",8:"Jordyn Tyson",9:"Caleb Downs",10:"Olaivavega Ioane",11:"Francis Mauigoa",12:"Mansoor Delane",13:"Spencer Fano",14:"Rueben Bain Jr.",15:"Kenyon Sadiq",16:"Makai Lemon",17:"Kadyn Proctor",18:"Dillon Thieneman",19:"Kayden McDonald",20:"Keldric Faulk",21:"Max Iheanachor",22:"Akheem Mesidor",23:"Blake Miller",24:"Denzel Boston",25:"R Mason Thomas",26:"Malachi Lawrence",27:"Omar Cooper Jr.",28:"Peter Woods",29:"Colton Hood",30:"Ty Simpson",31:"Caleb Lomu",32:"TJ Parker"},
    "Kiper": {1:"Fernando Mendoza",2:"David Bailey",3:"Jeremiyah Love",4:"Sonny Styles",5:"Arvell Reese",6:"Spencer Fano",7:"Carnell Tate",8:"Caleb Downs",9:"Mansoor Delane",10:"Jordyn Tyson",11:"Francis Mauigoa",12:"Rueben Bain Jr.",13:"Kadyn Proctor",14:"Olaivavega Ioane",15:"Akheem Mesidor",16:"Makai Lemon",17:"Kenyon Sadiq",18:"Dillon Thieneman",19:"Blake Miller",20:"Omar Cooper Jr.",21:"Monroe Freeling",22:"Keldric Faulk",23:"Max Iheanachor",24:"Denzel Boston",25:"TJ Parker",26:"Peter Woods",27:"Caleb Lomu",28:"KC Concepcion",29:"Malachi Lawrence",30:"Jermod McCoy",31:"Zion Young",32:"Ty Simpson"},
}


def _build_consensus():
    """Build consensus from all mock drafts."""
    from collections import Counter, defaultdict
    r1_count = Counter()
    avg_pick = defaultdict(list)
    total = len(MOCK_DRAFTS)
    for picks in MOCK_DRAFTS.values():
        for pick, player in picks.items():
            r1_count[player] += 1
            avg_pick[player].append(pick)

    results = []
    for player, count in r1_count.most_common(50):
        if count > total:
            continue
        picks = avg_pick[player]
        results.append({
            "name": player,
            "count": count,
            "total": total,
            "pct": round(count / total * 100),
            "avg_pick": round(sum(picks) / len(picks), 1),
            "min_pick": min(picks),
            "max_pick": max(picks),
        })
    return results


@app.get("/api/nfl/draft/consensus")
async def nfl_draft_consensus(with_kalshi: bool = False):
    """Get mock draft consensus, optionally with live Kalshi prices."""
    consensus = _build_consensus()

    if not with_kalshi:
        return {"sources": len(MOCK_DRAFTS), "consensus": consensus}

    # Fetch Kalshi R1 markets
    markets = await _fetch_kalshi_series("KXNFLDRAFTTOP")
    r1_markets = {}
    for m in markets:
        if "-R1-" not in m.get("ticker", ""):
            continue
        name = m.get("yes_sub_title", "").strip()
        if name:
            r1_markets[_normalize_name(name)] = m

    for player in consensus:
        norm = _normalize_name(player["name"])
        kalshi_m = None
        for kn, m in r1_markets.items():
            if norm == kn or (len(norm.split()) > 1 and norm.split()[-1] in kn):
                kalshi_m = m
                break

        if kalshi_m:
            ya = _parse_price(kalshi_m, "yes_ask")
            na = _parse_price(kalshi_m, "no_ask")
            yb = _parse_price(kalshi_m, "yes_bid")
            player["yes_ask"] = ya
            player["no_ask"] = na
            player["yes_bid"] = yb
            player["ticker"] = kalshi_m["ticker"]
            player["yes_edge"] = player["pct"] - ya
            player["no_edge"] = (100 - player["pct"]) - na

    return {"sources": len(MOCK_DRAFTS), "source_names": list(MOCK_DRAFTS.keys()), "consensus": consensus}


@app.get("/api/nfl/draft/overunder")
async def nfl_draft_overunder():
    """NFL Draft over/under pick markets from Kalshi with consensus comparison."""
    import re
    markets = await _fetch_kalshi_series("KXNFLDRAFTOU")
    consensus = {p["name"]: p for p in _build_consensus()}

    results = []
    for m in markets:
        ticker = m.get("ticker", "")
        title = m.get("title", "")
        # Parse: "Will X be drafted before pick 5.5 in 2026?"
        match = re.search(r"Will (.+?) be drafted before pick ([\d.]+)", title)
        if not match:
            continue
        name = match.group(1)
        line = float(match.group(2))

        ya = _parse_price(m, "yes_ask")
        yb = _parse_price(m, "yes_bid")
        na = _parse_price(m, "no_ask")
        nb = _parse_price(m, "no_bid")
        vol = int(float(m.get("volume_fp", 0) or 0))

        # Find consensus avg pick
        matched = _fuzzy_match_name(name, list(consensus.keys()))
        cons = consensus.get(matched, {}) if matched else {}
        avg_pick = cons.get("avg_pick")
        mock_pct = cons.get("pct")

        # Calculate consensus implied: what % of mocks have this player going before the line
        over_pct = None
        if matched and matched in consensus:
            picks = []
            for mock_picks in MOCK_DRAFTS.values():
                for pick, player in mock_picks.items():
                    if _normalize_name(player) == _normalize_name(matched):
                        picks.append(pick)
            if picks:
                over_pct = round(sum(1 for p in picks if p < line) / len(picks) * 100)

        results.append({
            "ticker": ticker,
            "name": name,
            "line": line,
            "yes_bid": yb,
            "yes_ask": ya,
            "no_bid": nb,
            "no_ask": na,
            "volume": vol,
            "avg_pick": avg_pick,
            "mock_pct": mock_pct,
            "over_pct": over_pct,
            "yes_edge": (over_pct - ya) if over_pct is not None and ya > 0 else None,
            "no_edge": ((100 - over_pct) - na) if over_pct is not None and na > 0 else None,
        })

    results.sort(key=lambda x: -(abs(x["yes_edge"] or 0) if (x["yes_edge"] or 0) > 0 else abs(x["no_edge"] or 0)))
    return results


# ---------------------------------------------------------------------------
# NFL Draft Markets (Kalshi)
# ---------------------------------------------------------------------------

def _kalshi_auth(method: str, path: str) -> dict:
    """Alias for the existing Kalshi auth helper."""
    return _kalshi_auth_headers(method, path)


async def _fetch_kalshi_series(series_ticker: str) -> list:
    """Fetch all markets under a Kalshi series ticker."""
    import httpx
    base = "https://api.elections.kalshi.com/trade-api/v2"
    all_markets = []
    cursor = None
    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            path = "/trade-api/v2/markets"
            headers = _kalshi_auth("GET", path)
            headers["accept"] = "application/json"
            params = {"series_ticker": series_ticker, "limit": 200}
            if cursor:
                params["cursor"] = cursor
            r = await client.get(f"{base}/markets", headers=headers, params=params)
            if r.status_code != 200:
                break
            data = r.json()
            all_markets.extend(data.get("markets", []))
            cursor = data.get("cursor")
            if not cursor or not data.get("markets"):
                break
    return all_markets


def _parse_price(market: dict, field: str) -> int:
    v = market.get(f"{field}_dollars") or market.get(field, 0)
    if v is None:
        return 0
    v = float(v)
    return int(round(v * 100)) if v < 1.1 else int(v)


@app.get("/api/nfl/draft")
async def nfl_draft(category: str = "top"):
    """NFL Draft markets from Kalshi.

    category: top (round 1 + top N), team_pos, drafted_by, positional
    """
    if category == "top":
        markets = await _fetch_kalshi_series("KXNFLDRAFTTOP")
        # Group by tier: R1, Top 3, Top 5, Top 10
        tier_order = ["Round 1", "Top 3", "Top 5", "Top 10"]
        groups = {}
        for m in markets:
            ticker = m.get("ticker", "")
            parts = ticker.split("-")
            if len(parts) < 4:
                continue
            tier = parts[2]  # R1, 3, 5, 10
            label = "Round 1" if tier == "R1" else f"Top {tier}"
            name = m.get("yes_sub_title") or m.get("no_sub_title", "")
            row = {
                "ticker": ticker,
                "name": name,
                "subtitle": m.get("title", ""),
                "yes_bid": _parse_price(m, "yes_bid"),
                "yes_ask": _parse_price(m, "yes_ask"),
                "last_price": _parse_price(m, "last_price"),
                "volume": int(float(m.get("volume_fp", 0) or 0)),
            }
            groups.setdefault(label, []).append(row)
        for k in groups:
            groups[k] = sorted(groups[k], key=lambda x: -x["yes_bid"])
        # Return in order: Round 1, Top 3, Top 5, Top 10
        return {k: groups[k] for k in tier_order if k in groups}

    elif category == "by_pick":
        # Individual pick markets
        pick1 = await _fetch_kalshi_series("KXNFLDRAFT1")
        picks = await _fetch_kalshi_series("KXNFLDRAFTPICK")
        all_markets = [m for m in (pick1 + picks) if m.get("status") == "active"]
        groups = {}
        for m in all_markets:
            ticker = m.get("ticker", "")
            parts = ticker.split("-")
            # KXNFLDRAFT1-26-FMEN (pick 1) or KXNFLDRAFTPICK-26-3-FMEN (picks 2-10)
            if "KXNFLDRAFT1-" in ticker:
                pick_num = 1
            elif len(parts) >= 4:
                try:
                    pick_num = int(parts[2])
                except ValueError:
                    continue
            else:
                continue
            label = f"Pick #{pick_num}"
            name = m.get("yes_sub_title") or m.get("no_sub_title", "")
            row = {
                "ticker": ticker,
                "name": name,
                "yes_bid": _parse_price(m, "yes_bid"),
                "yes_ask": _parse_price(m, "yes_ask"),
                "last_price": _parse_price(m, "last_price"),
                "volume": int(float(m.get("volume_fp", 0) or 0)),
            }
            groups.setdefault(label, []).append(row)
        for k in groups:
            groups[k] = sorted(groups[k], key=lambda x: -x["yes_bid"])
        # Return in pick order, only active markets
        active_picks = sorted([int(k.replace("Pick #", "")) for k in groups.keys()])
        ordered = {f"Pick #{i}": groups[f"Pick #{i}"] for i in active_picks}
        return {k: v for k, v in ordered.items() if v}

    elif category == "positional":
        pos_series = {
            "QB": "KXNFLDRAFTQB",
            "WR": "KXNFLDRAFTWR",
            "RB": "KXNFLDRAFTRB",
            "TE": "KXNFLDRAFTTE",
            "OL": "KXNFLDRAFTOL",
            "EDGE": "KXNFLDRAFTEDGE",
            "LB": "KXNFLDRAFTLB",
            "DB": "KXNFLDRAFTDB",
        }
        return {"positions": list(pos_series.keys())}

    elif category == "positional_detail":
        # Fetch a specific position's markets
        return {}  # handled by /api/nfl/draft/positional endpoint below

    elif category == "team_pos":
        markets = await _fetch_kalshi_series("KXNFLTEAM1POS")
        teams = {}
        for m in markets:
            ticker = m.get("ticker", "")
            parts = ticker.split("-")
            if len(parts) < 3:
                continue
            team = parts[1].replace("26", "")
            pos = parts[2]
            bid = _parse_price(m, "yes_bid")
            ask = _parse_price(m, "yes_ask")
            last = _parse_price(m, "last_price")
            if team not in teams:
                teams[team] = []
            teams[team].append({"pos": pos, "bid": bid, "ask": ask, "last": last, "ticker": ticker})
        for t in teams:
            teams[t] = sorted(teams[t], key=lambda x: -x["bid"])
        return dict(sorted(teams.items()))

    elif category == "drafted_by":
        markets = await _fetch_kalshi_series("KXNFLDRAFTTEAM")
        players = {}
        for m in markets:
            ticker = m.get("ticker", "")
            parts = ticker.split("-")
            if len(parts) < 3:
                continue
            player_code = parts[1].replace("26", "")
            team = parts[2]
            bid = _parse_price(m, "yes_bid")
            # Player name is in title: "Will Omar Cooper Jr. be drafted by Washington?"
            title = m.get("title", "")
            if "be drafted by" in title:
                name = title.split("Will ", 1)[-1].split(" be drafted by")[0]
            else:
                name = title
            if player_code not in players:
                players[player_code] = {"name": name, "teams": []}
            elif name and not players[player_code]["name"]:
                players[player_code]["name"] = name
            players[player_code]["teams"].append({"team": team, "bid": bid, "ticker": ticker})

        # Sort players by max bid desc, teams within player by bid desc
        result = {}
        for code in sorted(players.keys(), key=lambda c: -max(t["bid"] for t in players[c]["teams"])):
            info = players[code]
            active_teams = [t for t in info["teams"] if t["bid"] > 0]
            if active_teams:
                result[info["name"] or code] = sorted(active_teams, key=lambda x: -x["bid"])
        return result


@app.get("/api/nfl/draft/positional")
async def nfl_draft_positional(position: str = "QB"):
    """NFL Draft positional order markets from Kalshi.

    position: QB, WR, RB, TE, OL, EDGE, LB, DB
    """
    pos_series = {
        "QB": "KXNFLDRAFTQB",
        "WR": "KXNFLDRAFTWR",
        "RB": "KXNFLDRAFTRB",
        "TE": "KXNFLDRAFTTE",
        "OL": "KXNFLDRAFTOL",
        "EDGE": "KXNFLDRAFTEDGE",
        "LB": "KXNFLDRAFTLB",
        "DB": "KXNFLDRAFTDB",
    }
    series = pos_series.get(position.upper())
    if not series:
        raise HTTPException(400, f"Invalid position. Choose from: {', '.join(pos_series.keys())}")

    markets = await _fetch_kalshi_series(series)

    # Group by ordinal (P1, P2, P3, etc.)
    groups = {}
    ordinal_labels = {"P1": "1st", "P2": "2nd", "P3": "3rd", "P4": "4th", "P5": "5th"}
    for m in markets:
        ticker = m.get("ticker", "")
        parts = ticker.split("-")
        if len(parts) < 3:
            continue
        ord_code = parts[1].replace("26", "")  # e.g. P2
        label = f"{ordinal_labels.get(ord_code, ord_code)} {position.upper()}"
        name = m.get("yes_sub_title") or m.get("no_sub_title", "")
        bid = _parse_price(m, "yes_bid")
        ask = _parse_price(m, "yes_ask")
        last = _parse_price(m, "last_price")
        vol = int(float(m.get("volume_fp", 0) or 0))
        groups.setdefault(label, []).append({
            "ticker": ticker,
            "name": name,
            "yes_bid": bid,
            "yes_ask": ask,
            "last_price": last,
            "volume": vol,
        })

    for k in groups:
        groups[k] = sorted(groups[k], key=lambda x: -x["yes_bid"])
    # Return in ordinal order: 1st, 2nd, 3rd, 4th, 5th
    pos_upper = position.upper()
    ordered_keys = [f"{o} {pos_upper}" for o in ["1st", "2nd", "3rd", "4th", "5th"]]
    return {k: groups[k] for k in ordered_keys if k in groups}


# ---------------------------------------------------------------------------
# NFL Fantasy Football (Sleeper)
#
# Three upstream feeds, all free / no auth:
#   /v1/state/nfl                          -> current season + week
#   /v1/players/nfl                        -> player metadata (~15MB, slimmed on ingest)
#   /v1/projections/nfl/regular/{season}[/{week}]  -> projected pts + ADP
# Everything is cached in-process; the players blob is big enough that we only
# keep the handful of fields the tab renders.
# ---------------------------------------------------------------------------

_FF_POSITIONS = ("QB", "RB", "WR", "TE", "K", "DEF")
_FF_SCORING = {"ppr": ("pts_ppr", "adp_ppr"),
               "half_ppr": ("pts_half_ppr", "adp_half_ppr"),
               "std": ("pts_std", "adp_std")}

_FF_STATE = {"at": 0.0, "data": None}
_FF_PLAYERS = {"at": 0.0, "data": None}
_FF_PROJ = {}                      # cache key -> {"at": float, "data": dict}
_FF_STATE_TTL = 3600.0             # season/week rolls over slowly
_FF_PLAYERS_TTL = 12 * 3600.0      # roster metadata; injuries move faster than this
_FF_PROJ_TTL = 900.0
_ff_lock = asyncio.Lock()


async def _ff_get(url: str, timeout: float = 30.0):
    import httpx
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.get(url, headers={"accept": "application/json"})
        if r.status_code != 200:
            raise HTTPException(502, f"Sleeper returned {r.status_code} for {url}")
        return r.json()


async def _ff_state() -> dict:
    if _FF_STATE["data"] and time.time() - _FF_STATE["at"] < _FF_STATE_TTL:
        return _FF_STATE["data"]
    data = await _ff_get("https://api.sleeper.app/v1/state/nfl", timeout=10.0)
    _FF_STATE.update(at=time.time(), data=data)
    return data


async def _ff_players() -> dict:
    """player_id -> slim metadata, for fantasy-relevant positions only."""
    if _FF_PLAYERS["data"] and time.time() - _FF_PLAYERS["at"] < _FF_PLAYERS_TTL:
        return _FF_PLAYERS["data"]

    raw = await _ff_get("https://api.sleeper.app/v1/players/nfl", timeout=60.0)
    slim = {}
    for pid, p in raw.items():
        pos = p.get("position")
        if pos not in _FF_POSITIONS or not p.get("active"):
            continue
        slim[pid] = {
            "id": pid,
            "name": p.get("full_name") or f"{p.get('first_name','')} {p.get('last_name','')}".strip() or pid,
            "pos": pos,
            "team": p.get("team") or p.get("team_abbr") or "FA",
            "inj": p.get("injury_status"),
            "depth": p.get("depth_chart_order"),
            "search_rank": p.get("search_rank"),
            "years_exp": p.get("years_exp"),
        }
    del raw                                   # 15MB of JSON we do not want resident
    _FF_PLAYERS.update(at=time.time(), data=slim)
    return slim


async def _ff_projections(season: str, week=None) -> dict:
    """player_id -> stat dict. week=None gives season totals (which carry ADP)."""
    key = f"{season}/{week}" if week else season
    hit = _FF_PROJ.get(key)
    if hit and time.time() - hit["at"] < _FF_PROJ_TTL:
        return hit["data"]

    url = f"https://api.sleeper.app/v1/projections/nfl/regular/{season}"
    if week:
        url += f"/{week}"
    data = await _ff_get(url, timeout=30.0)
    data = {k: v for k, v in data.items() if isinstance(v, dict)}
    _FF_PROJ[key] = {"at": time.time(), "data": data}
    return data


def _ff_num(stats: dict, field: str):
    v = stats.get(field)
    if v is None:
        return None
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _ff_adp(stats: dict, field: str):
    """Sleeper parks undrafted players at 999/1000 — treat those as no ADP."""
    v = _ff_num(stats, field)
    return None if v is None or v >= 999 else v


@app.get("/api/nfl/fantasy/rankings")
async def nfl_fantasy_rankings(
    scoring: str = "ppr",
    position: str = "ALL",
    week: str = "season",
    limit: int = 250,
    search: str = "",
):
    """Fantasy rankings: projected points, ADP, and the gap between them.

    scoring:  ppr | half_ppr | std
    position: ALL | QB | RB | WR | TE | K | DEF | FLEX
    week:     "season" for full-season totals, or a week number (1-18)
    """
    scoring = scoring.lower()
    if scoring not in _FF_SCORING:
        raise HTTPException(400, f"Invalid scoring. Choose from: {', '.join(_FF_SCORING)}")
    pts_field, adp_field = _FF_SCORING[scoring]

    position = position.upper()
    if position == "FLEX":
        wanted = {"RB", "WR", "TE"}
    elif position == "ALL":
        wanted = set(_FF_POSITIONS)
    elif position in _FF_POSITIONS:
        wanted = {position}
    else:
        raise HTTPException(400, f"Invalid position. Choose from: ALL, FLEX, {', '.join(_FF_POSITIONS)}")

    state = await _ff_state()
    season = state.get("season") or str(datetime.now().year)

    wk = None
    if week != "season":
        try:
            wk = int(week)
        except (TypeError, ValueError):
            raise HTTPException(400, "week must be 'season' or a week number")
        if not 1 <= wk <= 18:
            raise HTTPException(400, "week must be between 1 and 18")

    async with _ff_lock:
        players = await _ff_players()
        # Season totals carry ADP even when the caller asked for a single week.
        season_proj = await _ff_projections(season)
        proj = season_proj if wk is None else await _ff_projections(season, wk)

    q = search.strip().lower()
    rows = []
    for pid, meta in players.items():
        if meta["pos"] not in wanted:
            continue
        if q and q not in meta["name"].lower():
            continue
        stats = proj.get(pid) or {}
        pts = _ff_num(stats, pts_field)
        adp = _ff_adp(season_proj.get(pid) or {}, adp_field)
        if not pts and adp is None:
            continue                          # irrelevant to fantasy this season
        rows.append({**meta, "proj": pts or 0.0, "adp": adp})

    rows.sort(key=lambda r: -r["proj"])

    # Overall + positional ranks are by projection; adp_delta is how much later
    # the draft room is taking him than the projection says it should.
    pos_seen = {}
    for i, r in enumerate(rows, 1):
        r["ovr_rank"] = i
        pos_seen[r["pos"]] = pos_seen.get(r["pos"], 0) + 1
        r["pos_rank"] = pos_seen[r["pos"]]
        r["pos_label"] = f"{r['pos']}{r['pos_rank']}"
        r["adp_delta"] = round(r["adp"] - i, 1) if r["adp"] is not None else None
        r.pop("search_rank", None)

    return {
        "season": season,
        "week": wk or "season",
        "current_week": state.get("week"),
        "scoring": scoring,
        "position": position,
        "total": len(rows),
        "players": rows[:max(1, min(limit, 500))],
    }


@app.get("/api/nfl/fantasy/state")
async def nfl_fantasy_state():
    """Current NFL season/week, plus what the fantasy caches are holding."""
    state = await _ff_state()
    return {
        "season": state.get("season"),
        "week": state.get("week"),
        "season_type": state.get("season_type"),
        "season_start_date": state.get("season_start_date"),
        "players_cached": len(_FF_PLAYERS["data"] or {}),
        "projections_cached": list(_FF_PROJ.keys()),
    }


# ---------------------------------------------------------------------------
# Fantasy draft board — multi-source consensus (PPR)
#
# Five public, no-auth sources. Each is normalised to "this source's rank for
# this player"; the board is the mean of whichever sources have him. Sources
# fail independently — a scrape that breaks drops out of the consensus rather
# than taking the endpoint down with it.
#
#   fantasypros  ECR from 100+ experts (scraped from the cheatsheet page)
#   espn         PPR draft rank + ADP + % rostered
#   yahoo        public draft analysis: avg pick, round, auction cost
#   ffc          FantasyFootballCalculator: ADP from real mock drafts
#   sleeper      ADP + season projections
# ---------------------------------------------------------------------------

_FF_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

_FF_TEAM_ALIAS = {"JAC": "JAX", "WSH": "WAS", "LA": "LAR", "OAK": "LV", "SD": "LAC",
                  "ARZ": "ARI", "TAM": "TB", "NOR": "NO", "KAN": "KC", "SFO": "SF",
                  "GNB": "GB", "NWE": "NE", "CLV": "CLE", "BLT": "BAL", "HST": "HOU"}

_FF_ESPN_TEAMS = {1:"ATL",2:"BUF",3:"CHI",4:"CIN",5:"CLE",6:"DAL",7:"DEN",8:"DET",
                  9:"GB",10:"TEN",11:"IND",12:"KC",13:"LV",14:"LAR",15:"MIA",16:"MIN",
                  17:"NE",18:"NO",19:"NYG",20:"NYJ",21:"PHI",22:"ARI",23:"PIT",24:"LAC",
                  25:"SF",26:"SEA",27:"TB",28:"WAS",29:"CAR",30:"JAX",33:"BAL",34:"HOU"}
_FF_ESPN_POS = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "DEF"}

_FF_SUFFIX_RE = re.compile(r"\b(jr|sr|ii|iii|iv|v)\.?$")
_FF_DEF_WORDS_RE = re.compile(r"\b(d/st|dst|def|defense)\b")

_FF_SRC_TTL = 1800.0
_FF_SRC_CACHE = {}                 # source key -> {"at": float, "data": dict}
_ff_board_lock = asyncio.Lock()


def _ff_team(t):
    if not t:
        return "FA"
    t = str(t).upper().strip()
    return _FF_TEAM_ALIAS.get(t, t)


def _ff_norm_name(n: str) -> str:
    if not n:
        return ""
    n = n.lower().replace("&", "and")
    n = _FF_DEF_WORDS_RE.sub("", n)
    n = re.sub(r"[.'’,\-]", "", n)
    n = re.sub(r"\s+", " ", n).strip()
    return _FF_SUFFIX_RE.sub("", n).strip()


def _ff_key(name: str, pos: str, team: str) -> str:
    """Defenses are named five different ways across these sources, so key them
    by team instead of by name. Everyone else keys on the normalised name."""
    pos = (pos or "").upper().replace("DST", "DEF").replace("D/ST", "DEF")
    if pos == "DEF":
        return f"DEF:{_ff_team(team)}"
    return _ff_norm_name(name)


def _ff_f(v):
    """FantasyPros hands back several numerics as strings ('1.30', '6')."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ff_pos(pos: str) -> str:
    pos = re.sub(r"\d+$", "", (pos or "").upper())
    return "DEF" if pos in ("DST", "D/ST") else pos


async def _ff_cached(key: str, fetcher):
    hit = _FF_SRC_CACHE.get(key)
    if hit and time.time() - hit["at"] < _FF_SRC_TTL:
        return hit["data"]
    data = await fetcher()
    _FF_SRC_CACHE[key] = {"at": time.time(), "data": data}
    return data


# FantasyPros publishes a separate cheatsheet per position, and those carry
# POSITIONAL tiers. The overall page's tiers are cross-positional, so "T3"
# there means something different from "RB T3".
_FF_FP_PAGES = {"QB": "qb-cheatsheets", "RB": "ppr-rb-cheatsheets",
                "WR": "ppr-wr-cheatsheets", "TE": "ppr-te-cheatsheets",
                "K": "k-cheatsheets", "DEF": "dst-cheatsheets"}


async def _ff_fp_page(slug: str) -> dict:
    """Fetch one FantasyPros cheatsheet and parse its embedded `ecrData`."""
    import httpx
    url = f"https://www.fantasypros.com/nfl/rankings/{slug}.php"
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
        r = await client.get(url, headers={"User-Agent": _FF_UA})
        r.raise_for_status()
    m = re.search(r"var\s+ecrData\s*=\s*(\{.*?\});\s*\n", r.text, re.S)
    if not m:
        raise RuntimeError(f"FantasyPros page shape changed — ecrData not found ({slug})")
    return json.loads(m.group(1))


def _ff_fp_rows(blob: dict) -> dict:
    out = {}
    for p in blob.get("players", []):
        pos = _ff_pos(p.get("player_position_id"))
        k = _ff_key(p.get("player_name"), pos, p.get("player_team_id"))
        out[k] = {
            "name": p.get("player_name"), "pos": pos, "team": _ff_team(p.get("player_team_id")),
            "rank": _ff_f(p.get("rank_ecr")), "ecr": _ff_f(p.get("rank_ave")),
            "std": _ff_f(p.get("rank_std")), "best": _ff_f(p.get("rank_min")),
            "worst": _ff_f(p.get("rank_max")), "tier": _ff_f(p.get("tier")),
            "bye": p.get("player_bye_week") or None,
        }
    return out


async def _ff_src_fantasypros() -> dict:
    """Expert Consensus Rank, scraped from the embedded `ecrData` blob."""
    blob = await _ff_fp_page("ppr-cheatsheets")
    return {"players": _ff_fp_rows(blob), "meta": {"experts": blob.get("total_experts"),
                                                   "updated": blob.get("last_updated")}}


async def _ff_fp_positional() -> dict:
    """Per-position tiers. Enrichment only — this is the same opinion as the
    overall FantasyPros feed, so it must never be counted as a sixth source."""
    async def one(pos, slug):
        blob = await _ff_fp_page(slug)
        return pos, _ff_fp_rows(blob)

    done = await asyncio.gather(*[one(p, s) for p, s in _FF_FP_PAGES.items()],
                                return_exceptions=True)
    out = {}
    for res in done:
        if isinstance(res, Exception):
            continue                       # that position simply has no tier
        pos, rows = res
        for k, row in rows.items():
            out[k] = {"pos_tier": int(row["tier"]) if row.get("tier") is not None else None,
                      "pos_ecr": row.get("ecr"), "pos_rank_fp": row.get("rank")}
    return out


async def _ff_src_espn() -> dict:
    import httpx
    url = ("https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/"
           f"{_FF_SEASON_HINT[0]}/segments/0/leaguedefaults/3?view=kona_player_info")
    filt = json.dumps({"players": {"limit": 350,
                                   "sortDraftRanks": {"sortPriority": 100, "sortAsc": True, "value": "PPR"}}})
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(url, headers={"User-Agent": _FF_UA, "accept": "application/json",
                                           "x-fantasy-filter": filt})
        r.raise_for_status()
        blob = r.json()
    out = {}
    for e in blob.get("players", []):
        p = e.get("player") or {}
        rank = ((p.get("draftRanksByRankType") or {}).get("PPR") or {}).get("rank")
        if not rank:
            continue
        pos = _FF_ESPN_POS.get(p.get("defaultPositionId"))
        team = _FF_ESPN_TEAMS.get(p.get("proTeamId"), "FA")
        own = p.get("ownership") or {}
        out[_ff_key(p.get("fullName"), pos, team)] = {
            "name": p.get("fullName"), "pos": pos, "team": team, "rank": rank,
            "adp": own.get("averageDraftPosition"), "owned": own.get("percentOwned"),
        }
    return {"players": out, "meta": {}}


async def _ff_src_yahoo() -> dict:
    """Yahoo's read-only public API — draft analysis, no OAuth required."""
    import httpx
    out = {}
    async with httpx.AsyncClient(timeout=25.0) as client:
        for start in (0, 100, 200):
            url = ("https://pub-api-ro.fantasysports.yahoo.com/fantasy/v2/game/nfl/players;"
                   f"position=ALL;start={start};count=100;sort=rank_season;out=draft_analysis?format=json")
            r = await client.get(url, headers={"User-Agent": _FF_UA})
            if r.status_code != 200:
                break
            game = r.json().get("fantasy_content", {}).get("game", [])
            node = next((g for g in game if isinstance(g, dict) and "players" in g), None)
            if not node:
                break
            pls = node["players"]
            for i in range(int(pls.get("count", 0) or 0)):
                ent = pls.get(str(i), {}).get("player")
                if not ent:
                    continue
                meta = ent[0]

                def field(k, sub=None):
                    for x in meta:
                        if isinstance(x, dict) and k in x:
                            return x[k][sub] if sub else x[k]
                    return None

                da = {}
                for item in (ent[1].get("draft_analysis") or []) if len(ent) > 1 else []:
                    da.update(item)

                def num(k):
                    v = da.get(k)
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        return None

                name = field("name", "full")
                pos = _ff_pos(field("display_position"))
                team = _ff_team(field("editorial_team_abbr"))
                out[_ff_key(name, pos, team)] = {
                    "name": name, "pos": pos, "team": team, "rank": start + i + 1,
                    "adp": num("average_pick"), "cost": num("average_cost"),
                    "pct": num("percent_drafted"),
                }
    return {"players": out, "meta": {}}


async def _ff_src_ffc() -> dict:
    """ADP from real mock drafts run on FantasyFootballCalculator."""
    import httpx
    url = ("https://fantasyfootballcalculator.com/api/v1/adp/ppr"
           f"?teams=12&year={_FF_SEASON_HINT[0]}&position=all")
    async with httpx.AsyncClient(timeout=25.0) as client:
        r = await client.get(url, headers={"User-Agent": _FF_UA})
        r.raise_for_status()
        blob = r.json()
    out = {}
    for i, p in enumerate(blob.get("players", []), 1):
        pos = _ff_pos(p.get("position"))
        out[_ff_key(p.get("name"), pos, p.get("team"))] = {
            "name": p.get("name"), "pos": pos, "team": _ff_team(p.get("team")),
            "rank": i, "adp": p.get("adp"), "std": p.get("stdev"),
            "high": p.get("high"), "low": p.get("low"), "bye": p.get("bye"),
            "times": p.get("times_drafted"),
        }
    meta = blob.get("meta") or {}
    return {"players": out, "meta": {"drafts": meta.get("total_drafts"),
                                     "window": f"{meta.get('start_date')} → {meta.get('end_date')}"}}


async def _ff_src_sleeper() -> dict:
    players = await _ff_players()
    proj = await _ff_projections(_FF_SEASON_HINT[0])
    ranked = []
    for pid, meta in players.items():
        st = proj.get(pid) or {}
        adp = _ff_adp(st, "adp_ppr")
        pts = _ff_num(st, "pts_ppr")
        if adp is None and not pts:
            continue
        ranked.append((adp if adp is not None else 9999, pid, meta, adp, pts))
    ranked.sort(key=lambda r: r[0])
    out = {}
    for i, (_, pid, meta, adp, pts) in enumerate(ranked, 1):
        name = meta["name"] if meta["pos"] != "DEF" else meta["team"]
        out[_ff_key(name, meta["pos"], meta["team"])] = {
            "name": meta["name"], "pos": meta["pos"], "team": meta["team"],
            "rank": i if adp is not None else None, "adp": adp, "proj": pts,
            "inj": meta.get("inj"), "sleeper_id": pid,
        }
    return {"players": out, "meta": {}}


_FF_SEASON_HINT = ["2026"]          # refreshed from Sleeper's state on each board build

_FF_SOURCES = {
    "fantasypros": ("FantasyPros ECR", _ff_src_fantasypros),
    "espn":        ("ESPN",            _ff_src_espn),
    "yahoo":       ("Yahoo",           _ff_src_yahoo),
    "ffc":         ("FF Calculator",   _ff_src_ffc),
    "sleeper":     ("Sleeper",         _ff_src_sleeper),
}


@app.get("/api/nfl/fantasy/draftboard")
async def nfl_fantasy_draftboard(
    position: str = "ALL",
    limit: int = 200,
    sources: str = "",
    search: str = "",
    min_sources: int = 1,
):
    """PPR draft board: consensus rank across every source that has the player.

    position: ALL | FLEX | QB | RB | WR | TE | K | DEF
    sources:  comma-separated subset of fantasypros,espn,yahoo,ffc,sleeper
    min_sources: drop players ranked by fewer than N sources (2 cuts the deep tail)
    """
    position = position.upper()
    if position == "FLEX":
        wanted = {"RB", "WR", "TE"}
    elif position == "ALL":
        wanted = set(_FF_POSITIONS)
    elif position in _FF_POSITIONS:
        wanted = {position}
    else:
        raise HTTPException(400, f"Invalid position. Choose from: ALL, FLEX, {', '.join(_FF_POSITIONS)}")

    picked = [s.strip().lower() for s in sources.split(",") if s.strip()] or list(_FF_SOURCES)
    unknown = [s for s in picked if s not in _FF_SOURCES]
    if unknown:
        raise HTTPException(400, f"Unknown source(s): {', '.join(unknown)}")

    state = await _ff_state()
    _FF_SEASON_HINT[0] = state.get("season") or _FF_SEASON_HINT[0]

    async with _ff_board_lock:
        results = await asyncio.gather(
            *[_ff_cached(k, _FF_SOURCES[k][1]) for k in picked], return_exceptions=True)

    loaded, src_meta = {}, []
    for key, res in zip(picked, results):
        label = _FF_SOURCES[key][0]
        if isinstance(res, Exception):
            src_meta.append({"key": key, "label": label, "ok": False,
                             "count": 0, "error": str(res)[:160]})
            continue
        loaded[key] = res["players"]
        src_meta.append({"key": key, "label": label, "ok": True,
                         "count": len(res["players"]), **(res.get("meta") or {})})

    if not loaded:
        raise HTTPException(502, "Every fantasy source failed — see /api/nfl/fantasy/state")

    # Positional tiers ride along with the FantasyPros source; if the scrape
    # fails the board still renders, just without them.
    pos_tiers = {}
    if "fantasypros" in loaded:
        try:
            pos_tiers = await _ff_cached("fantasypros_pos", _ff_fp_positional)
        except Exception:
            pos_tiers = {}

    # Union of players, then average whatever ranks exist for each.
    merged = {}
    for key, players in loaded.items():
        for pkey, row in players.items():
            m = merged.setdefault(pkey, {"key": pkey, "ranks": {}, "adp": {}, "src": {}})
            m["src"][key] = row
            rk = _ff_f(row.get("rank"))
            if rk:
                m["ranks"][key] = rk
            ad = _ff_f(row.get("adp"))
            if ad is not None:
                m["adp"][key] = round(ad, 1)

    q = search.strip().lower()
    rows = []
    for m in merged.values():
        src = m["src"]
        # Prefer the source with the fullest metadata for display fields.
        pick = lambda f: next((src[k][f] for k in ("fantasypros", "sleeper", "espn", "ffc", "yahoo")
                               if k in src and src[k].get(f)), None)
        pos = _ff_pos(pick("pos"))
        if pos not in wanted:
            continue
        name = pick("name") or m["key"]
        if pos == "DEF":
            name = f"{_ff_team(pick('team'))} D/ST"
        if q and q not in name.lower():
            continue

        ranks = m["ranks"]
        if len(ranks) < max(1, min_sources):
            continue
        vals = list(ranks.values())
        consensus = sum(vals) / len(vals)
        fp = src.get("fantasypros") or {}
        adps = list(m["adp"].values())

        rows.append({
            "key": m["key"], "name": name, "pos": pos, "team": _ff_team(pick("team")),
            "bye": pick("bye"), "inj": (src.get("sleeper") or {}).get("inj"),
            "ranks": {k: round(v, 1) for k, v in ranks.items()},
            "adp": m["adp"],
            "consensus": round(consensus, 2),
            "n_sources": len(vals),
            "high": round(min(vals), 1), "low": round(max(vals), 1),
            "spread": round(max(vals) - min(vals), 1),
            "tier": int(fp["tier"]) if fp.get("tier") is not None else None,
            "pos_tier": (pos_tiers.get(m["key"]) or {}).get("pos_tier"),
            "ecr_std": fp.get("std"),
            "proj": (src.get("sleeper") or {}).get("proj"),
            "adp_avg": round(sum(adps) / len(adps), 1) if adps else None,
            "adp_best": round(min(adps), 1) if adps else None,
        })

    rows.sort(key=lambda r: r["consensus"])
    pos_seen = {}
    for i, r in enumerate(rows, 1):
        r["ovr_rank"] = i
        pos_seen[r["pos"]] = pos_seen.get(r["pos"], 0) + 1
        r["pos_rank"] = pos_seen[r["pos"]]
        r["pos_label"] = f"{r['pos']}{r['pos_rank']}"
        # Positive = the market is letting him fall past where the board has him.
        r["value"] = round(r["adp_avg"] - i, 1) if r["adp_avg"] is not None else None

    return {
        "season": _FF_SEASON_HINT[0],
        "scoring": "ppr",
        "position": position,
        "sources": src_meta,
        "total": len(rows),
        "players": rows[:max(1, min(limit, 400))],
    }


# ---------------------------------------------------------------------------
# Unranked Upsets (Kalshi KXCFBUNRANKEDUPSET) — see upsets.py
# ---------------------------------------------------------------------------
if feature_on("upsets"):
    import upsets as _upsets
    _upsets.configure(_verify_trade_token)
    app.include_router(_upsets.router)

    @app.on_event("startup")
    def _upsets_start():
        _upsets.start()


# ---------------------------------------------------------------------------
# NFL trade forecasts (crowd guesses on Kalshi KXNFLTRADE) — see trades.py
# ---------------------------------------------------------------------------
if feature_on("trades"):
    import trades as _trades
    _trades.configure(_verify_trade_token)
    app.include_router(_trades.router)


# ---------------------------------------------------------------------------
# Flow collector (passive two-sided quotes on one game, manual switch) — see flow.py
# Off since 2026-12-04: the card is gone from the board. Add "flow" to
# DASH_FEATURES (and put FlowPanel back in App.jsx) to bring it back.
# ---------------------------------------------------------------------------
if feature_on("flow"):
    import flow as _flow
    _flow.configure(_verify_trade_token)
    app.include_router(_flow.router)
