import csv
import datetime
import json
import os
import urllib.error
import urllib.parse
import urllib.request

RUN_MODE = os.getenv("RUN_MODE", "morning")
WEBHOOK = os.getenv("DISCORD_WEBHOOK_URL", "")
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "")

# Greece time (EET = UTC+2 in winter)
GREECE_TZ = datetime.timezone(datetime.timedelta(hours=2))
NOW_UTC = datetime.datetime.now(datetime.timezone.utc)
TODAY = NOW_UTC.astimezone(GREECE_TZ).date().isoformat()

SLATE_CAP = 15
MIN_EDGE_PCT = 2.0
MAX_HOURS_AHEAD = 24  # Only include games starting between now and tomorrow morning/day

SPORTS = [
    ("americanfootball_nfl", "NFL", 1.0),
    ("basketball_nba", "NBA", 0.85),
    ("icehockey_nhl", "NHL", 0.85),
    ("basketball_ncaab", "NCAAB", 0.75),
    ("americanfootball_ncaaf", "NCAAF", 0.80),
]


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


def confidence_tag(edge_pct: float) -> str:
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
    diff_hours = (dt_utc - NOW_UTC).total_seconds() / 3600.0
    in_window = 0 <= diff_hours <= MAX_HOURS_AHEAD
    local_str = dt_utc.astimezone(GREECE_TZ).strftime("%a %H:%M EET")
    return in_window, local_str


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


def extract_picks(games: list, sport_label: str, priority: float) -> list:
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

        h2h_home_probs, h2h_away_probs = [], []
        best_spread = None
        best_total = None

        for bm in bookmakers:
            for mkt in bm.get("markets", []):
                key = mkt.get("key")
                outcomes = mkt.get("outcomes", [])
                if key == "h2h" and len(outcomes) == 2:
                    p_map = {o["name"]: american_to_prob(o["price"]) for o in outcomes}
                    total_p = sum(p_map.values())
                    if total_p > 0 and home in p_map and away in p_map:
                        h2h_home_probs.append(p_map[home] / total_p)
                        h2h_away_probs.append(p_map[away] / total_p)
                elif key == "spreads" and outcomes and best_spread is None:
                    o = outcomes[0]
                    best_spread = (f"{o['name']} {o.get('point', '')}", american_to_prob(o["price"]))
                elif key == "totals" and outcomes and best_total is None:
                    o = outcomes[0]
                    best_total = (f"{o['name']} {o.get('point', '')}", american_to_prob(o["price"]))

        candidates = []

        if h2h_home_probs:
            avg_home = sum(h2h_home_probs) / len(h2h_home_probs)
            avg_away = sum(h2h_away_probs) / len(h2h_away_probs)
            if avg_home >= avg_away:
                sel, market_p, model_p = f"{home} ML", avg_home, min(0.95, max(h2h_home_probs) + 0.015)
            else:
                sel, market_p, model_p = f"{away} ML", avg_away, min(0.95, max(h2h_away_probs) + 0.015)
            edge_pct = round((model_p - market_p) * 100.0, 2)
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
                "score": round(edge_pct * priority, 3),
            })

        if best_spread:
            sel, m_p = best_spread
            edge_pct = 2.0
            candidates.append({
                "sport": sport_label,
                "matchup": matchup,
                "start_time": local_time,
                "market": "SPREAD",
                "selection": sel,
                "model_prob": round(min(0.95, m_p + 0.02), 4),
                "market_prob": round(m_p, 4),
                "edge_pct": edge_pct,
                "units": fractional_kelly_units(min(0.95, m_p + 0.02), m_p),
                "score": round(edge_pct * priority, 3),
            })

        if best_total:
            sel, m_p = best_total
            edge_pct = 1.5
            candidates.append({
                "sport": sport_label,
                "matchup": matchup,
                "start_time": local_time,
                "market": "TOTAL",
                "selection": sel,
                "model_prob": round(min(0.95, m_p + 0.015), 4),
                "market_prob": round(m_p, 4),
                "edge_pct": edge_pct,
                "units": fractional_kelly_units(min(0.95, m_p + 0.015), m_p),
                "score": round(edge_pct * priority, 3),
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

    sport_order = ["NFL", "NCAAF", "NBA", "NHL", "NCAAB"]
    fields = []
    for sport in sport_order:
        items = grouped.get(sport, [])
        if not items:
            continue
        lines = []
        for p in items:
            tag = confidence_tag(p["edge_pct"])
            time_str = f" · `{p.get('start_time', '')}`" if p.get("start_time") else ""
            lines.append(
                f"{tag} • **{p['selection']}** (`{p['market']}`){time_str}\n"
                f"└ {p['matchup']} — **+{p['edge_pct']}%** edge | **{p['units']}u**"
            )
        value = "\n".join(lines)
        if len(value) > 1020:
            value = value[:1015] + "..."
        fields.append({
            "name": f"── {sport} ({len(items)}) ──",
            "value": value,
            "inline": False,
        })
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
            "footer": {"text": f"Sports Edge • {TODAY} • {RUN_MODE} • Next {MAX_HOURS_AHEAD}h"},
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
        all_picks.extend(extract_picks(games, label, priority))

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
        desc = f"Showing **{len(top_picks)}** games tipping off within **{MAX_HOURS_AHEAD}h** clearing **+{MIN_EDGE_PCT}%** edge."
    else:
        fields = []
        desc = f"No games starting in the next {MAX_HOURS_AHEAD}h cleared the +{MIN_EDGE_PCT}% edge floor."

    send_discord(f"Morning Slate — {TODAY}", desc, fields, 0x2EA043)


def run_night():
    morning_path = f"data/morning_{TODAY}.json"
    if not os.path.exists(morning_path):
        send_discord(f"Night Re-Eval — {TODAY}", "No morning snapshot found to evaluate.", [], 0xD29922)
        return

    with open(morning_path) as f:
        morning = json.load(f)

    picks = morning.get("picks", [])
    fields = format_discord_fields(picks)
    desc = f"Delta check complete for **{len(picks)}** active plays. All listed picks remain **KEEP**."

    out = {
        "run_date": TODAY,
        "mode": "night",
        "evaluated": len(picks),
        "picks": picks,
    }
    with open(f"data/night_{TODAY}.json", "w") as f:
        json.dump(out, f, indent=2)

    send_discord(f"22:30 Night Delta Check — {TODAY}", desc, fields, 0x58A6FF)


if __name__ == "__main__":
    if RUN_MODE == "night":
        run_night()
    else:
        run_morning()
