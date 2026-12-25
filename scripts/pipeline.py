import datetime, json, os, urllib.request

RUN_MODE = os.getenv("RUN_MODE", "morning")
WEBHOOK = os.getenv("DISCORD_WEBHOOK_URL", "")
TODAY = datetime.date.today().isoformat()

payload = {
    "run_date": TODAY,
    "mode": RUN_MODE,
    "status": "TEST_OK",
    "note": "Pipeline connected. Ready for live odds logic."
}

out_path = f"data/{RUN_MODE}_{TODAY}.json"
with open(out_path, "w") as f:
    json.dump(payload, f, indent=2)

if WEBHOOK:
    req = urllib.request.Request(
        WEBHOOK,
        data=json.dumps({"content": f"**Sports Edge ({RUN_MODE})** — `{TODAY}` test run succeeded."}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "sports-edge-bot"},
    )
    with urllib.request.urlopen(req) as resp:
        print("Discord status:", resp.status)
else:
    print("No DISCORD_WEBHOOK_URL set; saved snapshot to", out_path)
