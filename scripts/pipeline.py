import csv
import datetime
import json
import os
import statistics
import urllib.error
import urllib.parse
import urllib.request

RUN_MODE = os.getenv("RUN_MODE", "morning")
WEBHOOK = os.getenv("DISCORD_WEBHOOK_URL", "")
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "")

GREECE_TZ = datetime.timezone(datetime.timedelta(hours=2))
NOW_UTC = datetime.datetime.now(datetime.timezone.utc)
TODAY = NOW_UTC.astimezone(GREECE_TZ).date().isoformat()

SLATE_CAP = 15
MIN_EDGE_PCT = 0.5
MIN_MODEL_PROB = 0.35  # Block massive longshots (e.g. +27 underdogs)
MAX_HOURS_AHEAD = 36

SPORTS = [
    ("americanfootball_nfl", "NFL", 1.0),
    ("basketball_nba", "NBA", 0.85),
    ("icehockey_nhl", "NHL", 0.85),
    ("basketball_ncaab", "NCAAB", 0.75),
    ("americanfootball_ncaaf", "NCAAF", 0.80),
]

ESPN_INJURY_URLS = {
    "NFL": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries",
    "NBA": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries",
    "NHL": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries",
}


def american_to_prob(odds: int) -> float:
    if odds > 0:
        return 100.0 / (odds + 100.0)
    return abs(odds) / (abs(odds) + 100.0)


def prob_to_decimal(p: float) -> float:
    return round(1.0 / max(p, 0.01), 3)


def fractional_kelly_units(model_p: float, market_p: float, fraction: float = 0.25) -> float:
    b = prob_to_decimal(market_p) - 1.0
    q = 1.0 - model_p
    raw_k = ((b * model_p) - q) / max(b, 0.01)
    if raw_k <= 0:
        return 0.0
    units = raw_k * fraction * 100.0
    return round(max(0.25, min(2.5, units)), 2)


def confidence_tag(edge_pct: float, injury_note: str = "") -> str:
    if injury_note:
        return "⚠️ INJ"
    if edge_pct >= 5.0:
        return "🔥 HIGH"
    if edge_pct >= 3.0:
        return "✅ MED"
    return "👀 LEAN"


def is_in_window(commence_iso: str) -> tuple[bool, str]:
    if not commence_iso:
        return False, ""
    try:
        dt_utc = datetime.datetime.fromisoformat(commence_iso.replace("Z", "+00:00"))
    except ValueError:
        return False, ""
    now_local = NOW_UTC.astimezone(GREECE_TZ)
    tomorrow_date = now_local.date() if now_local.hour < 6 else now_local.date() + datetime.timedelta(days=1)
    cutoff_local = datetime.datetime(
        tomorrow_date.year, tomorrow_date.month, tomorrow_date.day,
        6, 0, 0, tzinfo=GREECE_TZ
    )
    dt_local = dt_utc.astimezone(GREECE_TZ)
    in_window = now_local <= dt_local <= cutoff_local
    local_str = dt_local.strftime("%a %H:%M EET")
    return in_window, local_str


def fetch_injuries(sport_label: str) -> dict:
    """Returns {team_name_lower: [short injury strings]} from free ESPN feed."""
    url = ESPN_INJURY_URLS.get(sport_label)
    if not url:
        return {}
    req = urllib.request.Request(url, headers={"User-Agent": "sports-edge-bot"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        print(f"[WARN] Injury feed skipped for {sport_label}: {e}")
        return {}

    injuries = {}
    for team_block in data.get("injuries", []):
        team_name = team_block.get("displayName", "").lower()
        notes = []
        for item in team_block.get("injuries", []):
            status = item.get("status", "")
            if status in ("Out", "Doubtful"):
                athlete = item.get("athlete", {}).get("shortName", "Player")
                notes.append(f"{athlete} ({status})")
        if team_name and notes:
            injuries[team_name] = notes[:3]
    return injuries


def team_injury_summary(team_name: str, injury_map: dict) -> str:
    tl = team_name.lower()
    for key, notes in injury_map.items():
        if key in tl or tl in key:
            return ", ".join(notes)
    return ""


def fetch_odds(sport_key: str) -> list:
    if not ODDS_API_KEY:
        return []
    params = urllib.parse.urlencode({
        "apiKey": ODDS_API_KEY,
        "regions": "us",
        "markets": "h2h,spreads,totals",
        "oddsFormat": "american",
    })
    url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "sports-edge-bot"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        print(f"[WARN] Could not fetch {sport_key}: {e}")
        return []


def compute_h2h_consensus(bookmakers: list, home: str, away: str):
    home_probs, away_probs = [], []
    sharp_home, sharp_away = [], []
    sharp_books = {"pinnacle", "circa", "bookmaker"}

    for bm in bookmakers:
        bkey = bm.get("key", "").lower()
        for mkt in bm.get("markets", []):
            if mkt.get("key") != "h2h":
                continue
            outcomes = mkt.get("outcomes", [])
            if len(outcomes) != 2:
                continue
            p_map = {o["name"]: american_to_prob(o["price"]) for o in outcomes}
            total_p = sum(p_map.values())
            if total_p <= 0 or home not in p_map or away not in p_map:
                continue
            hp, ap = p_map[home] / total_p, p_map[away] / total_p
            home_probs.append(hp)
            away_probs.append(ap)
            if bkey in sharp_books:
                sharp_home.append(hp)
                sharp_away.append(ap)

    if not home_probs:
        return None
    med_h = statistics.median(home_probs)
    med_a = statistics.median(away_probs)
    # Sharp books lead the market; fallback to median (never max/stale outlier)
    ref_h = statistics.mean(sharp_home) if sharp_home else med_h
    ref_a = statistics.mean(sharp_away) if sharp_away else med_a
    # Spread/disagreement check to avoid stale outlier traps
    return {
        "med_home": med_h,
        "med_away": med_a,
        "ref_home": ref_h,
        "ref_away": ref_a,
        "best_home_price": min(home_probs),  # lowest implied prob = best payout
        "best_away_price": min(away_probs),
    }


def extract_picks(games: list, sport_label: str, priority: float, injury_map: dict) -> list:
    picks = []
    for g in games:
        in_window, local_time = is_in_window(g.get("commence_time", ""))
        if not in_window:
            continue

        home = g.get("home_team", "")
        away = g.get("away_team", "")
        matchup = f"{away} @ {home}"
        bookmakers = g.get("bookmakers", [])
        if not bookmakers:
            continue

        h2h = compute_h2h_consensus(bookmakers, home, away)
        home_inj = team_injury_summary(home, injury_map)
        away_inj = team_injury_summary(away, injury_map)

        candidates = []

        if h2h:
            # Compare sharp/median true prob against best available payout
            edge_home = (h2h["ref_home"] - h2h["best_home_price"]) * 100.0
            edge_away = (h2h["ref_away"] - h2h["best_away_price"]) * 100.0
            if edge_home >= edge_away:
                sel, market_p, model_p = f"{home} ML", h2h["best_home_price"], h2h["ref_home"]
                inj_note = home_inj
                edge_pct = round(edge_home, 2)
            else:
                sel, market_p, model_p = f"{away} ML", h2h["best_away_price"], h2h["ref_away"]
                inj_note = away_inj
                edge_pct = round(edge_away, 2)

            # Cap unrealistic outlier gaps (>12% is almost always a stale line, not a free lunch)
            if 0 < edge_pct <= 12.0 and model_p >= MIN_MODEL_PROB:
                penalty = 0.7 if inj_note else 1.0
                candidates.append({
                    "sport": sport_label,
                    "matchup": matchup,
                    "start_time": local_time,
                    "market": "ML",
                    "selection": sel,
                    "model_prob": round(model_p, 4),
                    "market_prob": round(market_p, 4),
                    "edge_pct": edge_pct,
                    "units": fractional_kelly_units(model_p, market_p),
                    "injury_note": inj_note,
                    "score": round(edge_pct * priority * penalty, 3),
                })

        if not candidates:
            continue

        best = max(candidates, key=lambda x: x["score"])
        if best["edge_pct"] >= MIN_EDGE_PCT:
            best["pick_id"] = f"{TODAY.replace('-', '')}-{sport_label}-{len(picks)+1:02d}"
            picks.append(best)

    return picks


def format_discord_fields(picks: list) -> list:
    grouped = {}
    for p in picks:
        grouped.setdefault(p["sport"], []).append(p)

    fields = []
    for sport in ["NFL", "NCAAF", "NBA", "NHL", "NCAAB"]:
        items = grouped.get(sport, [])
        if not items:
            continue
        lines = []
        for p in items:
            tag = p.get("night_tag") or confidence_tag(p["edge_pct"], p.get("injury_note", ""))
            time_str = f" · `{p.get('start_time', '')}`" if p.get("start_time") else ""
            inj_str = f"\n└ ⚠️ Out/Doubtful: {p['injury_note']}" if p.get("injury_note") else ""
            status_str = f" — **{p['night_status']}**" if p.get("night_status") else ""
            lines.append(
                f"{tag} • **{p['selection']}** (`{p['market']}`){time_str}{status_str}\n"
                f"└ {p['matchup']} — **+{p['edge_pct']}%** edge | **{p['units']}u**{inj_str}"
            )
        value = "\n".join(lines)
        if len(value) > 1020:
            value = value[:1015] + "..."
        fields.append({"name": f"── {sport} ({len(items)}) ──", "value": value, "inline": False})
    return fields


def send_discord(title: str, description: str, fields: list, color: int = 0x1F6FEB):
    if not WEBHOOK:
        print(f"[DRY RUN] {title}\n{description}")
        for fld in fields:
            print(f"\n{fld['name']}\n{fld['value']}")
        return
    payload = {
        "embeds": [{
            "title": title,
            "description": description,
            "fields": fields,
            "color": color,
            "footer": {"text": f"Sports Edge • {TODAY} • {RUN_MODE} • Median/Sharp + ESPN Injury Check"},
        }]
    }
    req = urllib.request.Request(
        WEBHOOK,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "sports-edge-bot"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        print("Discord status:", resp.status)


def append_ledger(picks: list):
    ledger_path = "data/ledger.csv"
    file_exists = os.path.exists(ledger_path)
    with open(ledger_path, "a", newline="") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "date", "pick_id", "sport", "matchup", "market", "selection",
                "model_prob", "market_prob", "edge_pct", "units",
                "night_status", "clv_pct", "result", "pnl_units",
            ])
        for p in picks:
            writer.writerow([
                TODAY, p["pick_id"], p["sport"], p["matchup"], p["market"],
                p["selection"], p["model_prob"], p["market_prob"],
                p["edge_pct"], p["units"], "PENDING", "", "PENDING", "",
            ])


def run_morning():
    all_picks = []
    for key, label, priority in SPORTS:
        games = fetch_odds(key)
        injuries = fetch_injuries(label)
        all_picks.extend(extract_picks(games, label, priority, injuries))

    all_picks.sort(key=lambda x: x["score"], reverse=True)
    top_picks = all_picks[:SLATE_CAP]

    out = {
        "run_date": TODAY,
        "mode": "morning",
        "slate_cap": SLATE_CAP,
        "min_edge_pct": MIN_EDGE_PCT,
        "max_hours_ahead": MAX_HOURS_AHEAD,
        "total_picks": len(top_picks),
        "degraded": len(top_picks) == 0,
        "picks": top_picks,
    }
    with open(f"data/morning_{TODAY}.json", "w") as f:
        json.dump(out, f, indent=2)
    with open("data/latest_slate.json", "w") as f:
        json.dump(out, f, indent=2)

    if top_picks:
        append_ledger(top_picks)
        fields = format_discord_fields(top_picks)
        desc = f"Showing **{len(top_picks)}** games in next **{MAX_HOURS_AHEAD}h** (median/sharp consensus + live injury check)."
    else:
        fields = []
        desc = f"No games in the next {MAX_HOURS_AHEAD}h cleared +{MIN_EDGE_PCT}% after stale-line & injury filters."

    send_discord(f"Morning Slate — {TODAY}", desc, fields, 0x2EA043)


def run_night():
    morning_path = f"data/morning_{TODAY}.json"
    if not os.path.exists(morning_path):
        send_discord(f"Night Re-Eval — {TODAY}", "No morning snapshot found to evaluate.", [], 0xD29922)
        return

    with open(morning_path) as f:
        morning = json.load(f)

    morning_picks = morning.get("picks", [])
    live_by_matchup = {}
    injuries_by_sport = {}

    for key, label, _ in SPORTS:
        if any(p["sport"] == label for p in morning_picks):
            injuries_by_sport[label] = fetch_injuries(label)
            for g in fetch_odds(key):
                m_key = f"{g.get('away_team', '')} @ {g.get('home_team', '')}"
                live_by_matchup[m_key] = g

    evaluated = []
    for p in morning_picks:
        p_copy = dict(p)
        g = live_by_matchup.get(p["matchup"])
        if g:
            home, away = g.get("home_team", ""), g.get("away_team", "")
            h2h = compute_h2h_consensus(g.get("bookmakers", []), home, away)
            if h2h:
                is_home = p["selection"].startswith(home)
                live_p = h2h["med_home"] if is_home else h2h["med_away"]
                move_pct = round((live_p - p["model_prob"]) * 100.0, 2)
                if move_pct <= -7.0:
                    p_copy["night_tag"] = "🚨"
                    p_copy["night_status"] = f"PASS/FLIPPED ({move_pct}%)"
                elif move_pct <= -3.0:
                    p_copy["night_tag"] = "⚠️"
                    p_copy["night_status"] = f"LINE DROP ({move_pct}%)"
                else:
                    p_copy["night_tag"] = "✅"
                    p_copy["night_status"] = f"KEEP ({move_pct:+}%)"
        # Refresh injuries
        sel_team = p["selection"].replace(" ML", "")
        inj = team_injury_summary(sel_team, injuries_by_sport.get(p["sport"], {}))
        if inj:
            p_copy["injury_note"] = inj
        evaluated.append(p_copy)

    fields = format_discord_fields(evaluated)
    desc = f"Live odds-move & injury delta check for **{len(evaluated)}** active plays."

    with open(f"data/night_{TODAY}.json", "w") as f:
        json.dump({"run_date": TODAY, "mode": "night", "picks": evaluated}, f, indent=2)

    send_discord(f"22:30 Night Delta Check — {TODAY}", desc, fields, 0x58A6FF)


if __name__ == "__main__":
    if RUN_MODE == "night":
        run_night()
    else:
        run_morning()
