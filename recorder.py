"""Quoten-Rekorder: läuft alle 10 Minuten über GitHub Actions.

Speichert für Spiele der Top-Ligen den Quotenverlauf (vor dem Spiel + live)
als JSON-Dateien im Ordner <ziel>/odds/<fixture-id>.json.
Aufruf: python recorder.py <zielordner>
"""
import json
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

KEY = os.environ.get("APIFOOTBALL_KEY", "").strip().strip('"').strip("'")
BASE = "https://v3.football.api-sports.io"
TOP = [78, 79, 39, 140, 135, 61, 2, 3, 848, 88, 94, 81, 40]
TZ = "Europe/Berlin"
KEEP_DAYS = 7
used = 0


def get(path, **params):
    global used
    for attempt in range(3):
        r = requests.get(BASE + path, params=params, headers={"x-apisports-key": KEY}, timeout=30)
        used += 1
        if r.status_code == 429:
            time.sleep(5)
            continue
        r.raise_for_status()
        js = r.json()
        if js.get("errors"):
            raise RuntimeError(f"{path}: {js['errors']}")
        return js.get("response", [])
    return []


def berlin_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(TZ))
    except Exception:
        return datetime.now(timezone.utc) + timedelta(hours=1)


def fnum(x):
    try:
        return float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return None


def pick_prematch(bookmakers):
    """Pinnacle, sonst Median aller Buchmacher, für 1/X/2 und Ü/U 2,5."""
    per = {}
    pin = {}
    for bk in bookmakers:
        is_pin = "pinnacle" in str(bk.get("name", "")).lower()
        for bet in bk.get("bets", []):
            name = str(bet.get("name", "")).lower()
            for v in bet.get("values", []):
                val, q = str(v.get("value", "")).lower(), fnum(v.get("odd"))
                if not q:
                    continue
                key = None
                if name == "match winner":
                    key = {"home": "1", "draw": "X", "away": "2"}.get(val)
                elif name == "goals over/under":
                    key = {"over 2.5": "O2.5", "under 2.5": "U2.5"}.get(val)
                elif ("team to score first" in name or "first team to score" in name) and "half" not in name:
                    key = {"home": "NG1", "away": "NG2", "draw": "NG0", "no goal": "NG0"}.get(val)
                if key:
                    per.setdefault(key, []).append(q)
                    if is_pin:
                        pin[key] = q
    if len([k for k in pin if k in ("1", "X", "2")]) >= 3:
        rest = {k: round(statistics.median(v), 3) for k, v in per.items() if k not in pin}
        return {**rest, **pin}, "Pinnacle"
    if not per:
        return {}, ""
    return {k: round(statistics.median(v), 3) for k, v in per.items()}, f"Median {max(len(v) for v in per.values())} Buchm."


def pick_live(odds, goals_now=0):
    out = {}
    ng = {}
    for bet in odds or []:
        name = str(bet.get("name", "")).lower()
        for v in bet.get("values", []):
            if v.get("suspended"):
                continue
            val, q = str(v.get("value", "")).lower(), fnum(v.get("odd"))
            if not q:
                continue
            if name in ("fulltime result", "match winner", "1x2"):
                k = {"home": "1", "draw": "X", "away": "2"}.get(val)
                if k:
                    out[k] = q
            elif name in ("over/under line", "over/under", "match goals"):
                h = fnum(v.get("handicap"))
                if h == 2.5 and val in ("over", "under"):
                    out["O2.5" if val == "over" else "U2.5"] = q
            elif ("next goal" in name or "team to score next" in name or "which team will score" in name) and "half" not in name:
                k = {"home": "NG1", "1": "NG1", "away": "NG2", "2": "NG2", "no goal": "NG0", "none": "NG0"}.get(val)
                if k:
                    ng.setdefault(fnum(v.get("handicap")), {})[k] = q
    if ng:
        line = goals_now + 1 if (goals_now + 1) in ng else next(iter(ng))
        out.update(ng[line])
    return out


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def save(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))


def add_point(folder, f, point):
    fid = f["fixture"]["id"]
    path = os.path.join(folder, f"{fid}.json")
    data = load(path) or {
        "id": fid, "home": f["teams"]["home"]["name"], "away": f["teams"]["away"]["name"],
        "league": f["league"]["name"], "kickoff": f["fixture"]["date"], "points": []}
    pts = data["points"]
    if pts and point["phase"] == "live" and pts[-1]["phase"] == "live" and pts[-1].get("min") == point.get("min") and pts[-1]["q"] == point["q"]:
        return False
    if pts and point["phase"] == "pre" and pts[-1]["phase"] == "pre":
        last = pts[-1]
        same = all(abs((last["q"].get(k) or 0) - (point["q"].get(k) or 0)) < 0.005 for k in set(last["q"]) | set(point["q"]))
        age = (datetime.fromisoformat(point["t"]) - datetime.fromisoformat(last["t"])).total_seconds() / 60
        if same and age < 180:
            return False
    pts.append(point)
    data["points"] = pts[-400:]
    save(path, data)
    return True


def cleanup(folder):
    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    for name in os.listdir(folder):
        if not name.endswith(".json"):
            continue
        d = load(os.path.join(folder, name))
        try:
            if d and datetime.fromisoformat(d["kickoff"]) < cutoff:
                os.remove(os.path.join(folder, name))
        except Exception:
            pass


def main(target):
    if not KEY:
        print("APIFOOTBALL_KEY fehlt (GitHub → Settings → Secrets and variables → Actions)")
        return 1
    folder = os.path.join(target, "odds")
    os.makedirs(folder, exist_ok=True)
    now = berlin_now()
    stamp = now.isoformat(timespec="seconds")
    written = 0

    # 1) Live-Spiele: 1 Abfrage für die Liste + 1 pro Liga mit Live-Spielen
    live = [f for f in get("/fixtures", live="all") if f["league"]["id"] in TOP]
    by_league = {}
    for f in live:
        by_league.setdefault(f["league"]["id"], []).append(f)
    for lid, games in by_league.items():
        try:
            lo = {o["fixture"]["id"]: o.get("odds", []) for o in get("/odds/live", league=lid)}
        except Exception as e:
            print("live odds", lid, e)
            continue
        for f in games:
            q = pick_live(lo.get(f["fixture"]["id"]), (f["goals"]["home"] or 0) + (f["goals"]["away"] or 0))
            if not q:
                continue
            pt = {"t": stamp, "phase": "live", "min": f["fixture"]["status"].get("elapsed"),
                  "score": f"{f['goals']['home']}:{f['goals']['away']}", "src": "Live", "q": q}
            written += add_point(folder, f, pt)

    # 2) Vorab-Quoten: stündlich für alle Spiele der nächsten ~30 Std.,
    #    alle 10 Min. für Ligen mit Anpfiff in den nächsten 2 Std.
    hourly = now.minute < 10
    dates = [now.strftime("%Y-%m-%d")] + ([(now + timedelta(days=1)).strftime("%Y-%m-%d")] if now.hour >= 12 else [])
    upcoming = []
    for d in dates:
        try:
            upcoming += [f for f in get("/fixtures", date=d, timezone=TZ)
                         if f["league"]["id"] in TOP and f["fixture"]["status"].get("short") in ("NS", "TBD")]
        except Exception as e:
            print("fixtures", d, e)
    upcoming = list({f["fixture"]["id"]: f for f in upcoming}.values())
    groups = {}
    for f in upcoming:
        ko = datetime.fromisoformat(f["fixture"]["date"])
        hrs = (ko - now).total_seconds() / 3600
        if hrs < -0.2 or hrs > 30:
            continue
        if not hourly and hrs > 2:
            continue
        groups.setdefault((f["league"]["id"], f["league"]["season"], f["fixture"]["date"][:10]), []).append(f)
    for (lid, season, d), games in groups.items():
        ids = {f["fixture"]["id"]: f for f in games}
        page = 1
        while page <= 4:
            try:
                res = get("/odds", league=lid, season=season, date=d, timezone=TZ, page=page)
            except Exception as e:
                print("odds", lid, e)
                break
            for o in res:
                f = ids.get(o["fixture"]["id"])
                if not f:
                    continue
                q, src = pick_prematch(o.get("bookmakers", []))
                if q:
                    written += add_point(folder, f, {"t": stamp, "phase": "pre", "min": None, "score": None, "src": src, "q": q})
            if len(res) < 10:
                break
            page += 1

    cleanup(folder)
    print(f"{stamp}: {len(live)} Live-Spiele, {len(upcoming)} kommende, {written} Punkte gespeichert, {used} API-Abfragen")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "."))
