"""
Live-Analyse – kostenloses Dashboard für Live-Wetten (Fußball)
=============================================================
Holt sich selbst:
  - alle Live-Spiele, Spielstand und Minute          (API-Football, gratis 100 Abfragen/Tag)
  - Live-Statistik: Schüsse, Torschüsse, xG, Ecken, Rote Karten
  - Live-Quoten (1X2, Über/Unter, Beide treffen, Doppelte Chance)
  - optional Pinnacle-Vergleich                       (The Odds API, gratis 500 Credits/Monat)

Rechnet: Marge, faire Chance (Markt), Chance laut Statistik-Modell, Value, Ampel nach deinen Regeln:
  Quote 1,40–1,75 · Marge ≤ 7 % (über 9 % rot) · Minute 55–80 (ab 85 rot) · Value ≥ 5 % · Einsatz 2 % / 1 %

Start lokal:   pip install -r requirements.txt   und   streamlit run app.py
Online gratis: Streamlit Community Cloud (siehe Anleitung im Chat)
Schlüssel in .streamlit/secrets.toml bzw. in den Streamlit-Secrets:
  APIFOOTBALL_KEY = "..."      (Pflicht)
  ODDS_API_KEY    = "..."      (optional, für Pinnacle)
  APP_PASSWORT    = "..."      (optional, damit niemand sonst deine Abfragen verbraucht)
"""
import html
import math
import os
import re
import unicodedata
from datetime import datetime, timezone

import requests
import streamlit as st

st.set_page_config(page_title="Live-Analyse", page_icon="⚽", layout="centered")


def secret(name):
    try:
        return st.secrets.get(name) or os.getenv(name, "")
    except Exception:
        return os.getenv(name, "")


AF_KEY = str(secret("APIFOOTBALL_KEY")).strip().strip('"').strip("'").strip("“”„").strip()
ODDS_KEY = secret("ODDS_API_KEY")
PASSWORT = secret("APP_PASSWORT")

# ---------------- Regeln ----------------
Q_MIN, Q_MAX, Q_HIDE = 1.40, 1.75, 1.35
MARGE_OK, MARGE_MAX = 7.0, 9.0
MIN_FROM, MIN_TO, MIN_STOP = 55, 80, 85
VALUE_MIN = 5.0
LIGA_TORE = 2.9          # Tore pro Spiel im Schnitt (Grundannahme des Modells)


# ---------------- Hilfen ----------------
def de(x, d=2):
    return f"{x:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def norm(s):
    s = str(s or "").lower().replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


STOP = {"fc", "sc", "sv", "afc", "cf", "club", "the", "vfl", "vfb", "tsg", "ac", "as", "ssc", "us", "fk", "sk", "1."}


def toks(s):
    return [w for w in re.split(r"[^a-z0-9]+", norm(s)) if len(w) >= 3 and w not in STOP]


def fnum(v):
    try:
        return float(str(v).replace("%", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


# ---------------- Daten holen ----------------
AF = "https://v3.football.api-sports.io"


RAPID = "https://api-football-v1.p.rapidapi.com/v3"


def af_get(path, **params):
    """Erst direkt bei API-Sports, bei 401/403 automatisch über RapidAPI (falls der Key von dort stammt)."""
    tries = [(AF + path, {"x-apisports-key": AF_KEY}), (RAPID + path, {"x-rapidapi-key": AF_KEY, "x-rapidapi-host": "api-football-v1.p.rapidapi.com"})]
    last = None
    for url, hdr in tries:
        r = requests.get(url, params=params, headers=hdr, timeout=20)
        if r.status_code in (401, 403):
            last = r
            continue
        r.raise_for_status()
        js = r.json()
        errs = js.get("errors")
        if errs:
            raise RuntimeError(f"API-Football meldet: {errs}")
        st.session_state["af_left"] = r.headers.get("x-ratelimit-requests-remaining", "?")
        return js.get("response", [])
    raise RuntimeError(
        f"Zugriff verweigert ({last.status_code if last is not None else '?'}). Der API-Key wird nicht akzeptiert. "
        "Prüfen: 1) Key genau kopiert (ohne Leerzeichen, gerade Anführungszeichen in den Secrets)? "
        "2) E-Mail bei api-football bestätigt? 3) Im Dashboard unter 'My Access' ist der Key aktiv?")


@st.cache_data(ttl=60, show_spinner=False)
def live_fixtures():
    return af_get("/fixtures", live="all")


@st.cache_data(ttl=60, show_spinner=False)
def fixture_stats(fid):
    return af_get("/fixtures/statistics", fixture=fid)


@st.cache_data(ttl=45, show_spinner=False)
def live_odds(fid):
    return af_get("/odds/live", fixture=fid)


@st.cache_data(ttl=90, show_spinner=False)
def pinnacle_events():
    r = requests.get("https://api.the-odds-api.com/v4/sports/upcoming/odds",
                     params={"apiKey": ODDS_KEY, "regions": "eu", "markets": "h2h,totals", "oddsFormat": "decimal", "bookmakers": "pinnacle"}, timeout=20)
    r.raise_for_status()
    return r.json(), r.headers.get("x-requests-remaining", "?")


# ---------------- Statistik-Modell ----------------
FACT = [math.factorial(i) for i in range(26)]


def pois(k, lam):
    return math.exp(-lam) * lam ** k / FACT[k]


def outcome(lh, la, gh, ga):
    pH = pD = pA = btts = 0.0
    tot = [0.0] * 21
    for i in range(11):
        a = pois(i, lh)
        for j in range(11):
            pr = a * pois(j, la)
            tot[i + j] += pr
            h, w = gh + i, ga + j
            if h > w:
                pH += pr
            elif h == w:
                pD += pr
            else:
                pA += pr
            if h >= 1 and w >= 1:
                btts += pr
    return {"pH": pH, "pD": pD, "pA": pA, "tot": tot, "btts": btts}


def stat_map(stats_resp, home_id):
    """{'home': {...}, 'away': {...}} mit Zahlen."""
    out = {"home": {}, "away": {}}
    for t in stats_resp:
        side = "home" if t["team"]["id"] == home_id else "away"
        for s in t.get("statistics", []):
            out[side][s["type"]] = fnum(s["value"]) if s["value"] is not None else None
    return out


def model(minute, gh, ga, S):
    """Erwartete Resttore aus Spielzeit und Live-Statistik."""
    minute = max(1, min(minute, 120))
    end = 95 if minute < 90 else minute + 4
    cum = lambda t: t + 0.3 * t * t / 90          # später im Spiel fallen mehr Tore
    frac = max(0.0, (cum(end) - cum(minute)) / cum(95))
    h, a = S["home"], S["away"]
    g = lambda d, k: d.get(k) or 0
    parts, notes = [], []
    xg_h, xg_a = h.get("expected_goals"), a.get("expected_goals")
    if xg_h is not None and xg_a is not None:
        rate = (xg_h + xg_a) / minute * 90
        parts.append((rate / LIGA_TORE, 0.5))
        notes.append(f"xG {de(xg_h)} : {de(xg_a)}")
    sot = g(h, "Shots on Goal") + g(a, "Shots on Goal")
    if minute >= 10:
        parts.append(((sot / minute * 90) / 8.5, 0.35))
        shots = g(h, "Total Shots") + g(a, "Total Shots")
        parts.append(((shots / minute * 90) / 24, 0.15))
    tempo = 1.0
    if parts:
        w = sum(p[1] for p in parts)
        live = sum(math.log(min(max(p[0], 0.3), 3)) * p[1] for p in parts) / w
        trust = min(0.8, 0.3 + minute / 120)        # je später, desto mehr zählt die Live-Statistik
        tempo = math.exp(live * trust * 0.75)
    tempo = min(max(tempo, 0.55), 1.7)
    # Anteil Heim am nächsten Tor
    sh = []
    if xg_h is not None and xg_a is not None and xg_h + xg_a > 0:
        sh.append((xg_h / (xg_h + xg_a), 0.5))
    if g(h, "Shots on Goal") + g(a, "Shots on Goal") > 0:
        sh.append((g(h, "Shots on Goal") / (g(h, "Shots on Goal") + g(a, "Shots on Goal")), 0.3))
    poss = g(h, "Ball Possession")
    if poss:
        sh.append((poss / 100, 0.2))
    share = 0.53
    if sh:
        w = sum(x[1] for x in sh)
        live_share = sum(x[0] * x[1] for x in sh) / w
        share = 0.4 * 0.53 + 0.6 * (0.5 + (live_share - 0.5) * 0.8)
    share = min(max(share, 0.1), 0.9)
    lam = LIGA_TORE * frac * tempo
    rh, ra = int(g(h, "Red Cards")), int(g(a, "Red Cards"))
    lh = lam * share * (0.75 ** rh) * (1.2 ** ra)
    la = lam * (1 - share) * (0.75 ** ra) * (1.2 ** rh)
    if rh or ra:
        notes.append(f"Rote Karten {rh}:{ra}")
    o = outcome(lh, la, gh, ga)
    return {"lh": lh, "la": la, "lam": lh + la, "o": o, "p0": o["tot"][0], "tempo": tempo, "share": share,
            "g": gh + ga, "notes": notes, "sot": sot}


def p_model(m, market, value, handicap):
    """Chance laut Statistik-Modell für eine Quote, sonst None."""
    mk, v = norm(market), norm(value)
    o = m["o"]
    if re.search(r"double", mk):
        if v in ("home/draw", "1x", "home or draw"):
            return o["pH"] + o["pD"]
        if v in ("draw/away", "x2", "draw or away"):
            return o["pD"] + o["pA"]
        if v in ("home/away", "12", "home or away"):
            return o["pH"] + o["pA"]
        return None
    if re.search(r"both teams", mk):
        return o["btts"] if v.startswith("yes") else 1 - o["btts"] if v.startswith("no") else None
    if re.search(r"over/under|match goals|total", mk) and not re.search(r"half|team|corner|card|asian", mk):
        line = fnum(handicap) if handicap is not None else fnum(re.sub(r"[^\d.,]", "", v))
        if line is None:
            return None
        need = line - m["g"]
        if need < 0:
            return 1.0 if v.startswith("over") else 0.0
        k = math.floor(need)
        under = sum(m["o"]["tot"][: k + 1])
        return 1 - under if v.startswith("over") else under if v.startswith("under") else None
    if re.search(r"fulltime result|match winner|1x2", mk) and not re.search(r"half", mk):
        return {"home": o["pH"], "draw": o["pD"], "away": o["pA"], "1": o["pH"], "x": o["pD"], "2": o["pA"]}.get(v)
    return None


# ---------------- Auswertung ----------------
NAMES = {"home": "1 (Heim)", "draw": "X", "away": "2 (Auswärts)", "home/draw": "1X", "draw/away": "X2", "home/away": "12", "yes": "Ja", "no": "Nein", "over": "Über", "under": "Unter"}
MARKET_DE = [(r"fulltime result|match winner", "Endergebnis 1X2"), (r"double", "Doppelte Chance"), (r"both teams", "Beide treffen"),
             (r"over/under|match goals|total", "Über/Unter")]


def market_de(name):
    for rx, de_name in MARKET_DE:
        if re.search(rx, norm(name)):
            return de_name
    return name


def label(value, handicap):
    v = norm(value)
    base = NAMES.get(v.split(" ")[0] if v.split(" ")[0] in ("over", "under") else v, value)
    return f"{base} {de(fnum(handicap), 1)}" if handicap not in (None, "") and fnum(handicap) is not None else base


def judge(t, minute):
    r, y, g = [], [], []
    q = t["q"]
    if Q_MIN <= q <= Q_MAX:
        g.append("Quote im Zielbereich")
    elif q < Q_MIN:
        y.append("Quote unter 1,40")
    elif q <= 2.2:
        y.append("Quote über 1,75 – Treffer eher unter 60 %")
    else:
        r.append("Quote zu hoch für den 60-%-Plan")
    if t["margin"] is None:
        y.append("Marge unbekannt")
    elif t["margin"] > MARGE_MAX:
        r.append(f"Marge {de(t['margin'], 1)} % – über 9 %")
    elif t["margin"] > MARGE_OK:
        y.append(f"Marge {de(t['margin'], 1)} % etwas teuer")
    else:
        g.append(f"Marge {de(t['margin'], 1)} % ok")
    if minute >= MIN_STOP:
        r.append(f"Minute {minute} – letzte 5 Minuten")
    elif minute < MIN_FROM:
        y.append(f"Minute {minute} – erst ab 55")
    elif minute > MIN_TO:
        y.append(f"Minute {minute} – nach 80 nur klein")
    else:
        g.append(f"Minute {minute} passt")
    v = t["value"]
    if v is None:
        y.append("keine Statistik-Chance für diesen Markt")
    elif v > 25:
        y.append(f"Value {de(v, 1)} % – zu schön, prüfen")
    elif v >= VALUE_MIN:
        g.append(f"Value +{de(v, 1)} % laut Statistik")
    elif v >= 0:
        y.append(f"nur +{de(v, 1)} % Value – knapp")
    elif v > -5:
        y.append(f"Value {de(v, 1)} % – leicht unter fair")
    else:
        r.append(f"Value {de(v, 1)} % – Quote zu niedrig")
    if t["pin_value"] is not None:
        (g if t["pin_value"] >= VALUE_MIN else y).append(f"gegen Pinnacle {'+' if t['pin_value'] >= 0 else ''}{de(t['pin_value'], 1)} %")
    if t["p_model"] is not None and abs(t["p_model"] - t["p_market"]) > 0.15:
        y.append(f"Statistik {de(t['p_model'] * 100, 0)} % vs. Markt {de(t['p_market'] * 100, 0)} % – weit auseinander")
    p = t["p_model"] if t["p_model"] is not None else t["p_market"]
    if p < 0.55:
        y.append(f"Chance nur {de(p * 100, 0)} %")
    lvl = "no" if r else "small" if y else "go"
    return lvl, r + y, g


def analyse(odds_resp, m, minute, pin=None):
    tips = []
    if not odds_resp:
        return tips
    for bet in odds_resp[0].get("odds", []):
        name = bet.get("name", "")
        if not re.search(r"fulltime result|match winner|double|both teams|over/under|match goals", norm(name)) or re.search(r"half|team|corner|card|asian|1st|2nd", norm(name)):
            continue
        vals = [v for v in bet.get("values", []) if not v.get("suspended") and fnum(v.get("odd")) and fnum(v.get("odd")) > 1]
        # nach Linie gruppieren (Über/Unter 2,5 …)
        groups = {}
        for v in vals:
            groups.setdefault(str(v.get("handicap") or ""), []).append(v)
        for hcp, grp in groups.items():
            qs = [fnum(v["odd"]) for v in grp]
            s = sum(1 / q for q in qs)
            dc = re.search(r"double", norm(name)) is not None
            full = (len(grp) >= 3 and dc and 1.85 < s < 2.7) or (not dc and len(grp) >= 2 and 0.95 < s < 1.4)
            base = s / 2 if dc else s
            for v in grp:
                q = fnum(v["odd"])
                p_mk = (1 / q) / base if full else (1 / q) / 1.06
                pm = p_model(m, name, v["value"], v.get("handicap"))
                lab = label(v["value"], v.get("handicap"))
                mkt = market_de(name)
                pin_p = pin.get((mkt, lab)) if pin else None
                t = {"markt": mkt, "auswahl": lab, "q": q, "margin": (base - 1) * 100 if full else None,
                     "p_market": p_mk, "p_model": pm, "value": (pm * q - 1) * 100 if pm is not None else None,
                     "pin_value": (pin_p * q - 1) * 100 if pin_p else None, "main": v.get("main")}
                if q < Q_HIDE:
                    continue
                t["lvl"], t["why_bad"], t["why_good"] = judge(t, minute)
                tips.append(t)
    order = {"go": 0, "small": 1, "no": 2}
    tips.sort(key=lambda t: (order[t["lvl"]], -(t["value"] if t["value"] is not None else -99), abs(t["q"] - 1.57)))
    return tips


def pinnacle_map(home, away):
    """Faire Pinnacle-Chancen für 1X2 und Über/Unter, Schlüssel (markt, auswahl)."""
    evs, left = pinnacle_events()
    st.session_state["odds_left"] = left
    q = set(toks(home) + toks(away))
    best, sc = None, 0
    for e in evs:
        if not str(e.get("sport_key", "")).startswith("soccer"):
            continue
        t = toks(e["home_team"]) + toks(e["away_team"])
        s = sum(1 for w in q if any(w in x or x in w for x in t))
        if s > sc:
            best, sc = e, s
    if not best or sc < 2:
        return {}
    out = {}
    for b in best.get("bookmakers", []):
        for mk in b.get("markets", []):
            if mk["key"] == "h2h":
                s = sum(1 / o["price"] for o in mk["outcomes"])
                for o in mk["outcomes"]:
                    lab = "1 (Heim)" if o["name"] == best["home_team"] else "2 (Auswärts)" if o["name"] == best["away_team"] else "X"
                    out[("Endergebnis 1X2", lab)] = (1 / o["price"]) / s
            elif mk["key"] == "totals":
                by = {}
                for o in mk["outcomes"]:
                    by.setdefault(o.get("point"), []).append(o)
                for pt, os_ in by.items():
                    if len(os_) == 2 and pt is not None:
                        s = sum(1 / o["price"] for o in os_)
                        for o in os_:
                            out[("Über/Unter", f"{'Über' if o['name'].lower().startswith('over') else 'Unter'} {de(pt, 1)}")] = (1 / o["price"]) / s
    return out


def bank_stake(lvl, bank):
    r = lambda v: max(0.5, round(v * 2) / 2)
    return r(bank * 0.02) if lvl == "go" else r(bank * 0.01) if lvl == "small" else 0


# ---------------- Oberfläche ----------------
CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@600;700&family=Barlow:wght@400;500;600;700&display=swap');
:root{--bg:#F5F3F0;--card:#FFFFFF;--ink:#221A14;--mut:#6B6158;--line:#E2DBD3;--acc:#B4501A;--h:#1F5FBF;--a:#C2412D;
 --good:#1E7A48;--goodbg:#E2F3E8;--mid:#8A6A12;--midbg:#F6EED8;--bad:#A23B2E;--badbg:#F6E5E2;--d:"Barlow Condensed","Arial Narrow",sans-serif}
.stApp{background:var(--bg)}
html,body,.stApp,p,li,label,input,button{font-family:"Barlow","Segoe UI",system-ui,sans-serif!important}
.block-container{max-width:720px;padding-top:1.2rem}
.wr-title{font-family:var(--d);font-weight:700;font-size:2.4rem;line-height:1.05;margin:.2rem 0 .1rem;color:var(--ink)}
.wr-lead{color:var(--mut);margin:0 0 .8rem;font-size:.95rem}
.stButton>button[kind="primary"]{background:var(--acc)!important;border-color:var(--acc)!important;color:#fff!important;font-weight:700;font-size:1.05rem;min-height:48px;border-radius:8px}
.stTextInput input,.stNumberInput input{background:var(--card)!important;border-radius:8px!important;font-size:16px!important;color:var(--ink)!important}
.wr-card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin:10px 0;color:var(--ink)}
.wr-game{font-family:var(--d);font-weight:700;font-size:1.9rem;line-height:1.1;padding-bottom:6px;border-bottom:3px solid var(--acc);color:var(--ink)}
.wr-game .h{color:var(--h)}.wr-game .a{color:var(--a)}
.wr-meta{color:var(--mut);font-size:.92rem;margin-top:6px}
.wr-big{font-family:var(--d);font-weight:700;font-size:3.6rem;line-height:1;color:var(--acc)}
.wr-kpis{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:10px}
.wr-kpis div{border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:var(--card)}
.wr-kpis span{display:block;font-size:.75rem;color:var(--mut);text-transform:uppercase;letter-spacing:.05em}
.wr-kpis b{font-family:var(--d);font-size:1.45rem;color:var(--ink)}
.wr-bar{display:flex;height:14px;border-radius:7px;overflow:hidden;background:var(--line);margin-top:12px}
.wr-bar i{display:block;height:100%}
.wr-small{font-size:.85rem;color:var(--mut);margin-top:6px}
.wr-h2{font-family:var(--d);font-weight:700;font-size:1.5rem;margin:18px 0 4px;color:var(--ink)}
.wr-tip{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin:10px 0;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 10px;align-items:center;color:var(--ink)}
.wr-tip.go{border:2px solid var(--good)}.wr-tip.small{border-left:6px solid var(--mid)}.wr-tip.no{border-left:6px solid var(--bad);opacity:.85}
.wr-tip h4{margin:0;padding:0;font-size:1.02rem;font-weight:600;color:var(--ink)}
.wr-q{font-family:var(--d);font-size:1.7rem;font-weight:700;text-align:right;line-height:1;color:var(--ink)}
.wr-q small{display:block;font-family:"Barlow",sans-serif;font-size:.72rem;color:var(--mut);font-weight:600}
.wr-amp{font-family:var(--d);font-weight:700;font-size:.95rem;text-transform:uppercase;letter-spacing:.03em;padding:2px 10px;border-radius:99px;margin-right:6px}
.wr-amp.go{background:var(--good);color:#fff}.wr-amp.small{background:var(--midbg);color:var(--mid)}.wr-amp.no{background:var(--badbg);color:var(--bad)}
.wr-no{font-family:var(--d);font-weight:700;display:inline-grid;place-items:center;width:28px;height:28px;border-radius:50%;background:var(--bg);color:var(--mut);margin-right:6px}
.wr-tip.go .wr-no{background:var(--good);color:#fff}
.wr-chips{grid-column:1/-1;display:grid;grid-template-columns:repeat(auto-fit,minmax(86px,1fr));gap:6px;margin-top:6px}
.wr-chips div{border:1px solid var(--line);border-radius:8px;padding:5px 8px}
.wr-chips span{display:block;font-size:.68rem;color:var(--mut);text-transform:uppercase;letter-spacing:.05em}
.wr-chips b{font-family:var(--d);font-size:1.15rem;color:var(--ink)}
.wr-chips b.g{color:var(--good)}.wr-chips b.m{color:var(--mid)}.wr-chips b.r{color:var(--bad)}
.wr-tip ul{grid-column:1/-1;margin:4px 0 0;padding-left:18px;font-size:.86rem}
.wr-tip li.r{color:var(--bad)}.wr-tip li.y{color:var(--mid)}.wr-tip li.g{color:var(--good)}
.wr-status{border-radius:10px;padding:10px 12px;font-weight:600;margin:10px 0}
.wr-status.bad{background:var(--badbg);color:var(--bad)}
.wr-stat{display:grid;grid-template-columns:3em minmax(0,1fr) 3em;gap:8px;align-items:center;margin:8px 0;font-variant-numeric:tabular-nums}
.wr-stat .n{font-weight:700}.wr-stat .n:last-child{text-align:right}
.wr-stat .bar{display:grid;grid-template-columns:1fr 1fr;gap:3px}.wr-stat .bar small{grid-column:1/-1;text-align:center;color:var(--mut);font-size:.8rem}
.wr-stat .l,.wr-stat .r{height:9px;border-radius:5px;background:var(--line);position:relative;overflow:hidden}
.wr-stat .l i{position:absolute;right:0;top:0;bottom:0;background:var(--h)}.wr-stat .r i{position:absolute;left:0;top:0;bottom:0;background:var(--a)}
</style>
"""


def H(x):
    return html.escape(str(x))


AMP = {"go": "Setzen", "small": "Nur klein", "no": "Finger weg"}


def tip_card(t, k, bank):
    v = t["value"]
    vc = "" if v is None else "g" if v >= 5 else "m" if v >= 0 else "r"
    mc = "" if t["margin"] is None else "g" if t["margin"] <= 7 else "m" if t["margin"] <= 9 else "r"
    p = t["p_model"] if t["p_model"] is not None else t["p_market"]
    bad_cls = "r" if t["lvl"] == "no" else "y"
    reasons = "".join(f'<li class="{bad_cls}">{H(x)}</li>' for x in t["why_bad"]) + "".join(f'<li class="g">{H(x)}</li>' for x in t["why_good"])
    num_html = f'<span class="wr-no">{k}</span>' if k else ""
    stat_txt = de(t["p_model"] * 100, 0) + " %" if t["p_model"] is not None else "–"
    marge_txt = de(t["margin"], 1) + " %" if t["margin"] is not None else "–"
    val_txt = (("+" if v >= 0 else "") + de(v, 1) + " %") if v is not None else "–"
    stake_txt = de(bank_stake(t["lvl"], bank)) + " €" if t["lvl"] != "no" else "–"
    return (
        f'<div class="wr-tip {t["lvl"]}">'
        f'<h4>{num_html}<span class="wr-amp {t["lvl"]}">{AMP[t["lvl"]]}</span>{H(t["markt"])}: <b>{H(t["auswahl"])}</b></h4>'
        f'<div class="wr-q">{de(t["q"])}<small>Live-Quote</small></div>'
        '<div class="wr-chips">'
        f'<div><span>Statistik</span><b>{stat_txt}</b></div>'
        f'<div><span>Markt</span><b>{de(t["p_market"] * 100, 0)} %</b></div>'
        f'<div><span>Marge</span><b class="{mc}">{marge_txt}</b></div>'
        f'<div><span>Value</span><b class="{vc}">{val_txt}</b></div>'
        f'<div><span>Faire Quote</span><b>{de(1 / p)}</b></div>'
        f'<div><span>Einsatz</span><b>{stake_txt}</b></div>'
        f'</div><ul>{reasons}</ul></div>'
    )


def ui():
    st.markdown(CSS, unsafe_allow_html=True)
    st.markdown('<div class="wr-title">⚽ Live-Analyse</div><p class="wr-lead">Live-Spiele, Statistik und Quoten – automatisch, mit Ampel nach deinen Regeln.</p>', unsafe_allow_html=True)
    if PASSWORT and st.session_state.get("ok") is not True:
        pw = st.text_input("Passwort", type="password")
        if pw == PASSWORT:
            st.session_state["ok"] = True
            st.rerun()
        elif pw:
            st.error("Falsches Passwort.")
        st.stop()
    if not AF_KEY:
        st.error("APIFOOTBALL_KEY fehlt – in den Secrets eintragen.")
        st.stop()

    with st.expander("⚙️ Bankroll & Regeln"):
        bank = st.number_input("Bankroll €", min_value=10.0, value=float(st.session_state.get("bank", 100.0)), step=10.0)
        st.session_state["bank"] = bank
        left = H(st.session_state.get("af_left", "?"))
        odds_left = f' · Odds API: {H(st.session_state.get("odds_left", "?"))}' if ODDS_KEY else ""
        st.markdown(
            f'<div class="wr-kpis"><div><span>Setzen (2 %)</span><b>{de(bank_stake("go", bank))} €</b></div>'
            f'<div><span>Nur klein (1 %)</span><b>{de(bank_stake("small", bank))} €</b></div></div>'
            '<p class="wr-small">Quote 1,40–1,75 · Marge ≤ 7 % (über 9 % rot) · Minute 55–80 · Value ≥ 5 % · max. 3 Wetten/Tag · Stopp nach 3 Verlusten · keine Kombis</p>'
            f'<p class="wr-small">API-Football übrig heute: {left}{odds_left}</p>', unsafe_allow_html=True)
    bank = st.session_state.get("bank", 100.0)

    suche = st.text_input("Team suchen (leer = alle Live-Spiele)", placeholder="z. B. Werder")
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        st.stop()
    if suche.strip():
        q = toks(suche)
        fx = [f for f in fx if any(w in norm(f["teams"]["home"]["name"] + " " + f["teams"]["away"]["name"]) for w in q)]
    if not fx:
        st.markdown('<div class="wr-card"><b>Gerade kein passendes Live-Spiel.</b><p class="wr-small">Probier es, wenn Spiele laufen – z. B. Bundesliga samstags ab 15:30 Uhr.</p></div>', unsafe_allow_html=True)
        st.stop()
    fx.sort(key=lambda f: (0 if MIN_FROM <= (f["fixture"]["status"].get("elapsed") or 0) <= MIN_TO else 1, f["league"]["name"]))
    labels = [f"{f['teams']['home']['name']} {f['goals']['home']}:{f['goals']['away']} {f['teams']['away']['name']} · {f['fixture']['status'].get('elapsed') or 0}' · {f['league']['name']}" for f in fx]
    i = st.selectbox(f"{len(fx)} Live-Spiele (Minute 55–80 zuerst)", range(len(fx)), format_func=lambda k: labels[k])
    f = fx[i]
    fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
    gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]

    if not st.button("Analysieren", type="primary", use_container_width=True):
        st.markdown('<p class="wr-small">Jede Analyse braucht 2 Abfragen (Statistik + Quoten). Gratis: 100 am Tag.</p>', unsafe_allow_html=True)
        st.stop()

    with st.spinner("Hole Statistik und Live-Quoten …"):
        try:
            S = stat_map(fixture_stats(fid), f["teams"]["home"]["id"])
            od = live_odds(fid)
        except Exception as e:
            st.error(f"Fehler beim Laden: {e}")
            st.stop()
        pin = {}
        if ODDS_KEY:
            try:
                pin = pinnacle_map(home, away)
            except Exception:
                pin = {}
    m = model(minute, gh, ga, S)
    nh = m["lh"] / m["lam"] * (1 - m["p0"]) * 100 if m["lam"] else 0
    na = m["la"] / m["lam"] * (1 - m["p0"]) * 100 if m["lam"] else 0
    p1 = 1 - m["p0"]
    fair1 = de(1 / p1) if p1 > 0 else "–"
    o = m["o"]

    st.markdown(
        '<div class="wr-card">'
        f'<div class="wr-game"><span class="h">{H(home)}</span> {gh}:{ga} <span class="a">{H(away)}</span></div>'
        f'<div class="wr-meta">{H(f["league"]["country"])} · {H(f["league"]["name"])} · <b>{minute}\'</b></div>'
        f'<div style="margin-top:12px" class="wr-big">{de(p1 * 100, 0)} %</div>'
        f'<div class="wr-small">Chance, dass noch ein Tor fällt · faire Quote {fair1} · kein Tor mehr {de(m["p0"] * 100, 0)} %</div>'
        '<div class="wr-kpis">'
        f'<div><span>Erwartete Resttore</span><b>{de(m["lam"])}</b></div>'
        f'<div><span>Tempo</span><b>{de(m["tempo"])}×</b></div>'
        f'<div><span>Endstand 1 / X / 2</span><b>{de(o["pH"] * 100, 0)} / {de(o["pD"] * 100, 0)} / {de(o["pA"] * 100, 0)} %</b></div>'
        f'<div><span>Beide treffen</span><b>{de(o["btts"] * 100, 0)} %</b></div>'
        '</div>'
        f'<div class="wr-bar"><i style="width:{nh:.1f}%;background:var(--h)"></i><i style="width:{m["p0"] * 100:.1f}%;background:var(--line)"></i><i style="width:{na:.1f}%;background:var(--a)"></i></div>'
        f'<div class="wr-small">Nächstes Tor: {H(home)} {de(nh, 0)} % · kein Tor {de(m["p0"] * 100, 0)} % · {H(away)} {de(na, 0)} %</div>'
        '</div>', unsafe_allow_html=True)

    keys = [("Ball Possession", "Ballbesitz %", 0), ("expected_goals", "xG", 2), ("Shots on Goal", "Schüsse aufs Tor", 0), ("Total Shots", "Schüsse", 0),
            ("Corner Kicks", "Ecken", 0), ("Dangerous Attacks", "Gefährl. Angriffe", 0), ("Yellow Cards", "Gelb", 0), ("Red Cards", "Rot", 0)]
    rows = ""
    for k, lab, d in keys:
        a, b = S["home"].get(k), S["away"].get(k)
        if a is None and b is None:
            continue
        a, b = a or 0, b or 0
        t = (a + b) or 1
        rows += (f'<div class="wr-stat"><span class="n" style="color:var(--h)">{de(a, d)}</span><div class="bar"><small>{lab}</small>'
                 f'<span class="l"><i style="width:{a / t * 100:.0f}%"></i></span><span class="r"><i style="width:{b / t * 100:.0f}%"></i></span></div>'
                 f'<span class="n" style="color:var(--a)">{de(b, d)}</span></div>')
    notes = f'<p class="wr-small">{H(" · ".join(m["notes"]))}</p>' if m["notes"] else ""
    st.markdown(f'<div class="wr-h2">Wer ist besser?</div><div class="wr-card">{rows or "Keine Statistik für dieses Spiel."}{notes}</div>', unsafe_allow_html=True)

    tips = analyse(od, m, minute, pin)
    if not od:
        st.markdown('<div class="wr-status bad">Für dieses Spiel gibt es gerade keine Live-Quoten (Markt gesperrt oder Liga nicht abgedeckt). Die Prognose oben gilt trotzdem.</div>', unsafe_allow_html=True)
        st.stop()
    good = [t for t in tips if t["lvl"] != "no"]
    no = [t for t in tips if t["lvl"] == "no"]
    head = '<div class="wr-h2">Rangliste</div>' + ('<div class="wr-status bad">Kein Tipp erfüllt deine Regeln – auslassen.</div>' if not good else "")
    st.markdown(head + "".join(tip_card(t, k, bank) for k, t in enumerate(good[:8], 1)), unsafe_allow_html=True)
    if no:
        with st.expander(f"🔴 {len(no)}× Finger weg anzeigen"):
            st.markdown("".join(tip_card(t, 0, bank) for t in no), unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Quote vor dem Setzen in deiner App prüfen. Die Statistik-Chance ist ein Modell, keine Garantie. Wetten ab 18.</p>', unsafe_allow_html=True)


ui()
