"""One-off: fill in missed NFL closing lines from ParlayAPI's historical closing odds.

Run from GitHub Actions (workflow "NFL Backfill Closing Lines") with a game date
(Eastern, e.g. 2026-11-29). Two paid calls (receptions + receiving yards, about
10 credits each). The raw answers are saved to data/nfl_backfill/ and every
usable line is added to that day's snapshot file with label "closing_backfill",
so the next model run attaches Close / CLV to the picks.

Only games that already have a closing capture of their own are skipped.
"""
import argparse
import csv
import gzip
import json
import os
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

import update_odds as uo
import nfl_snapshot as ns
from nfl_snapshot import MARKET_MAP, BOOKS, SPORT, append_rows, player_key

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "nfl_backfill"
MARKETS = ("player_receptions", "player_reception_yds")
MIN_BALANCE = ns.CREDIT_RESERVE
CLOSE_LEAD_MIN = 5   # stored as captured 5 minutes before kickoff unless the data says otherwise


def events_for(date):
    """Games on this date, from our own snapshots (same event IDs as the picks)."""
    events, closed = {}, set()
    path = ns.SNAP_DIR / f"{date}.csv.gz"
    if not path.exists():
        return [], closed
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            away, _, home = r["matchup"].partition(" @ ")
            events[r["event_id"]] = {"id": r["event_id"], "home_team": home.strip(), "away_team": away.strip(),
                                     "commence_time": r["commence_time"]}
            if r["label"] in ("closing", "closing_backfill"):
                closed.add(r["event_id"])
    return list(events.values()), closed


def records(data, event=None):
    """Yield flat prop dicts from either a flat list or an Odds-API style tree."""
    if isinstance(data, list):
        for x in data:
            yield from records(x, event)
        return
    if not isinstance(data, dict):
        return
    if "player" in data and ("line" in data or "point" in data):
        d = dict(data)
        if event:
            for k in ("home_team", "away_team", "commence_time"):
                d.setdefault(k, event.get(k))
            d.setdefault("event_id", event.get("id") or event.get("event_id"))
        yield d
        return
    if isinstance(data.get("bookmakers"), list):
        ev = {k: data.get(k) for k in ("id", "event_id", "home_team", "away_team", "commence_time")}
        for bm in data["bookmakers"]:
            for mk in bm.get("markets") or []:
                pairs = {}
                for o in mk.get("outcomes") or []:
                    key = (o.get("description") or o.get("player"), o.get("point"))
                    side = str(o.get("name", "")).lower()
                    pairs.setdefault(key, {})[side] = o.get("price")
                for (player, point), sides in pairs.items():
                    yield {"player": player, "line": point, "over_price": sides.get("over"),
                           "under_price": sides.get("under"), "bookmaker": bm.get("key") or bm.get("title"),
                           "market_key": mk.get("key"), "last_update": mk.get("last_update") or bm.get("last_update"),
                           "event_id": ev.get("id") or ev.get("event_id"), "home_team": ev.get("home_team"),
                           "away_team": ev.get("away_team"), "commence_time": ev.get("commence_time")}
        return
    for k in ("data", "events", "results", "rows", "props", "odds"):
        if k in data:
            yield from records(data[k], event)


def to_rows(recs, events, closed, market_key):
    lookup = uo.make_event_lookup(events)
    out, why = [], Counter()
    for p in recs:
        market = MARKET_MAP.get(str(p.get("market_key") or market_key))
        book = uo.norm(p.get("bookmaker") or p.get("book") or "")
        line = uo.number(p.get("line", p.get("point")))
        over = uo.valid_american_odds(p.get("over_price", p.get("over_odds")))
        under = uo.valid_american_odds(p.get("under_price", p.get("under_odds")))
        if not market or book not in BOOKS or line is None or over is None or under is None or not p.get("player"):
            why["incomplete / other book"] += 1
            continue
        event = uo.match_event(p, lookup)
        if not event:
            why["no game"] += 1
            continue
        if event["id"] in closed:
            why["already has a close"] += 1
            continue
        tip = uo.parse_time(event["commence_time"])
        seen = uo.parse_time(p.get("last_update")) if p.get("last_update") else None
        captured = seen if seen and timedelta(0) < tip - seen <= timedelta(minutes=90) else tip - timedelta(minutes=CLOSE_LEAD_MIN)
        d = uo.event_details(event)
        out.append({"captured_at": captured.isoformat(timespec="seconds"), "label": "closing_backfill",
                    "minutes_to_tip": round((tip - captured).total_seconds() / 60, 1), "event_id": event["id"],
                    "game_date": d["game_date"], "commence_time": event["commence_time"], "matchup": d["matchup"],
                    "book": book, "player": str(p["player"]).strip(), "market": market, "line": line,
                    "over_odds": over, "under_odds": under, "age_seconds": ""})
    return out, why


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="game date, Eastern (YYYY-MM-DD)")
    a = ap.parse_args()
    key = os.environ.get("PARLAY_API_KEY", "").strip()
    if not key:
        print("ERROR: PARLAY_API_KEY is missing.")
        return 1
    events, closed = events_for(a.date)
    print(f"{a.date}: {len(events)} games in our snapshots, {len(closed)} already have a close")
    if not events or len(closed) == len(events):
        print("Nothing to backfill.")
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    all_rows = []
    for mk in MARKETS:
        params = {"date": a.date, "markets": mk, "bookmakers": ",".join(BOOKS), "regions": "us",
                  "oddsFormat": "american"}
        saved = OUT / f"{a.date}_{mk}.json"
        if saved.exists():   # already downloaded: reuse it, no credits
            data, usage = json.loads(saved.read_text(encoding="utf-8")), {"last": 0, "remaining": None}
        else:
            try:
                data, usage = uo.request_json(f"/historical/sports/{SPORT}/closing-odds", params, key)
            except Exception as e:
                print(f"ERROR {mk}: {e}")
                continue
            saved.write_text(json.dumps(data, indent=1)[:5_000_000], encoding="utf-8")
        recs = list(records(data))
        rows, why = to_rows(recs, events, closed, mk)
        print(f"{mk}: credits {usage.get('last')} | remaining {usage.get('remaining')} | records {len(recs)} "
              f"| usable rows {len(rows)} | skipped {dict(why)}")
        if not recs:
            print("Response shape:", json.dumps(data, default=str)[:1500])
        all_rows += rows
        rem = usage.get("remaining")
        if rem is not None and rem < MIN_BALANCE:
            print(f"Stopping: balance {rem} is under {MIN_BALANCE}.")
            break
    if all_rows:
        append_rows(all_rows)
        print("Rows by book:", dict(Counter(r["book"] for r in all_rows)))
        print("Games filled:", len({r["event_id"] for r in all_rows}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
