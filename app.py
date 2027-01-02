"""
Live-Analyse – kostenloses Dashboard für Live-Wetten (Fußball)
=============================================================
Holt sich selbst:
  - alle Live-Spiele, Spielstand und Minute          (API-Football, gratis 100 Abfragen/Tag)
  - Live-Statistik: Schüsse, Torschüsse, xG, Ecken, Rote Karten
  - Live-Quoten (1X2, Über/Unter, Beide treffen, Doppelte Chance)
  - optional Pinnacle-Vergleich                       (The Odds API, gratis 500 Credits/Monat)

Rechnet: Marge, faire Chance (Markt), Chance laut Statistik-Modell, Value, Ampel nach deinen Regeln:
  Quote 1,70–2,50 · Marge ≤ 7 % (über 9 % rot) · Minute 55–80 (ab 85 rot) · Value ≥ 5 % · Einsatz 2 % / 1 %

Start lokal:   pip install -r requirements.txt   und   streamlit run app.py
Online gratis: Streamlit Community Cloud (siehe Anleitung im Chat)
Schlüssel in .streamlit/secrets.toml bzw. in den Streamlit-Secrets:
  APIFOOTBALL_KEY = "..."      (Pflicht)
  ODDS_API_KEY    = "..."      (optional, für Pinnacle)
  APP_PASSWORT    = "..."      (optional, damit niemand sonst deine Abfragen verbraucht)
"""
import html
import json
import math
import os
import re
import unicodedata
from datetime import datetime, timezone, timedelta

import requests
import streamlit as st

st.set_page_config(page_title="Live-Analyse", page_icon="⚽", layout="centered")


def secret(name):
    try:
        return st.secrets.get(name) or os.getenv(name, "")
    except Exception:
        return os.getenv(name, "")


AF_KEY = str(secret("APIFOOTBALL_KEY")).strip().strip('"').strip("'").strip("“”„").strip()
ODDS_KEY = _clean_key = str(secret("ODDS_API_KEY") or "").strip().strip('"').strip("'").strip("“”„").strip()
PASSWORT = secret("APP_PASSWORT")
_clean = lambda x: str(x or "").strip().strip('"').strip("'").strip("“”„").strip()
CLAUDE_KEY = _clean(secret("ANTHROPIC_API_KEY"))
GEMINI_KEY = _clean(secret("GEMINI_API_KEY"))
CLAUDE_MODEL = _clean(secret("CLAUDE_MODEL")) or "claude-haiku-5-5"
GEMINI_MODEL = _clean(secret("GEMINI_MODEL")) or "gemini-flash-latest"
GITHUB_REPO = _clean(secret("GITHUB_REPO")) or "ekalakpape97-hash/live-analyse"
GH_TOKEN = _clean(secret("GITHUB_TOKEN"))
DATA_REPO = _clean(secret("DATA_REPO"))

# ---------------- Regeln ----------------
Q_MIN, Q_MAX, Q_HIDE = 1.70, 2.50, 1.35     # dein Quotenbereich (überall gleich)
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


def berlin_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Berlin"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=1)))


def _tick():
    """Auf der Spielseite mit Schnell-Aktualisierung ändert sich dieser Wert alle X Sek. -> frische Daten."""
    return st.session_state.get("fast_tick", 0)


@st.cache_data(ttl=60, show_spinner=False)
def _fixture_stats(fid, tick):
    return af_get("/fixtures/statistics", fixture=fid)


def fixture_stats(fid):
    return _fixture_stats(fid, _tick())


@st.cache_data(ttl=45, show_spinner=False)
def _live_odds(fid, tick):
    return af_get("/odds/live", fixture=fid)


def live_odds(fid):
    return _live_odds(fid, _tick())


@st.cache_data(ttl=60, show_spinner=False)
def fixture_fast(fid, tick):
    """Ein Spiel komplett (Spielstand, Minute, Ereignisse, Statistik) mit 1 Abfrage."""
    r = af_get("/fixtures", id=fid)
    return r[0] if r else None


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


DC_RHO = -0.06   # Dixon-Coles: 0:0 und 1:1 kommen öfter vor als reines Poisson sagt


def outcome(lh, la, gh, ga):
    pH = pD = pA = btts = 0.0
    tot = [0.0] * 21
    tau = {(0, 0): 1 - lh * la * DC_RHO, (0, 1): 1 + lh * DC_RHO, (1, 0): 1 + la * DC_RHO, (1, 1): 1 - DC_RHO}
    for i in range(11):
        a = pois(i, lh)
        for j in range(11):
            pr = a * pois(j, la) * max(tau.get((i, j), 1.0), 0.0)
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
    z = sum(tot) or 1.0
    return {"pH": pH / z, "pD": pD / z, "pA": pA / z, "tot": [x / z for x in tot], "btts": btts / z}


def fit_strength(pre):
    """Vorab-Quoten (1/X/2 + Über/Unter 2,5) -> erwartete Tore pro Team für 90 Min. (Heim, Gast)"""
    if not pre or not all(pre.get(k) for k in ("1", "X", "2")):
        return None
    s1 = sum(1 / pre[k] for k in ("1", "X", "2"))
    t1 = {k: (1 / pre[k]) / s1 for k in ("1", "X", "2")}
    to = None
    if pre.get("O2.5") and pre.get("U2.5"):
        s2 = 1 / pre["O2.5"] + 1 / pre["U2.5"]
        to = (1 / pre["O2.5"]) / s2
    def err(lh, la):
        o = outcome(lh, la, 0, 0)
        e = (o["pH"] - t1["1"]) ** 2 + (o["pD"] - t1["X"]) ** 2 + (o["pA"] - t1["2"]) ** 2
        return e + ((1 - sum(o["tot"][:3]) - to) ** 2 if to is not None else 0)
    best = min(((err(i / 10, j / 10), i, j) for i in range(2, 46, 2) for j in range(2, 46, 2)))
    bi, bj = best[1], best[2]
    best = min(((err(i / 10, j / 10), i, j) for i in range(max(1, bi - 2), bi + 3) for j in range(max(1, bj - 2), bj + 3)))
    return best[1] / 10, best[2] / 10


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def pre_prior(fid):
    """Teamstärke aus den Vorab-Quoten (Pinnacle bevorzugt) – ändert sich nach Anpfiff nicht mehr, daher lange gecacht."""
    try:
        pre = pick_pre(prematch_odds(fid))
    except Exception:
        return None
    st_ = fit_strength(pre)
    if not st_:
        return None
    return {"lh": st_[0], "la": st_[1], "src": pre.get("src", "")}


def model_from_pre(pre, minute, gh, ga):
    """Ersatz-Modell ohne Live-Statistik: Teamstärke aus den Quoten VOR dem Spiel, hochgerechnet auf die Restzeit."""
    bl = fit_strength(pre)
    if not bl:
        return None
    minute = max(1, min(minute, 120))
    end = 95 if minute < 90 else minute + 4
    cum = lambda t: t + 0.3 * t * t / 90
    frac = max(0.0, (cum(end) - cum(minute)) / cum(95))
    lh, la = bl[0] * frac, bl[1] * frac
    o = outcome(lh, la, gh, ga)
    return {"lh": lh, "la": la, "lam": lh + la, "o": o, "p0": o["tot"][0], "tempo": 1.0, "share": bl[0] / sum(bl),
            "g": gh + ga, "notes": ["ohne Live-Statistik: Stärke aus den Vorab-Quoten"], "sot": 0, "mo": None, "sicher": "niedrig", "pre_model": True}


# ---------------- Druck der letzten Minuten (Momentum) ----------------
@st.cache_resource
def snap_store():
    return {}


def _snap(S):
    g = lambda side, k: (S[side].get(k) or 0)
    return {side: {"xg": S[side].get("expected_goals"), "sot": g(side, "Shots on Goal"), "shots": g(side, "Total Shots"),
                   "box": g(side, "Shots insidebox"), "cor": g(side, "Corner Kicks")} for side in ("home", "away")}


def momentum(fid, minute, S):
    """Vergleicht mit einem früheren Stand (8–25 Min. alt) -> Werte der letzten Minuten, sonst None."""
    if not fid:
        return None
    hist = snap_store().get(fid, [])
    old = [h for h in hist if 8 <= minute - h[0] <= 25]
    if not old:
        return None
    m0, s0 = old[0]
    now = _snap(S)
    d = {side: {k: ((now[side][k] or 0) - (s0[side][k] or 0)) if now[side][k] is not None and s0[side][k] is not None else None
                for k in now[side]} for side in now}
    return {"win": minute - m0, "d": d}


def record_snap(fid, minute, S):
    if not fid or not (S["home"] or S["away"]):
        return
    hist = snap_store().setdefault(fid, [])
    if not hist or hist[-1][0] != minute:
        hist.append((minute, _snap(S)))
        del hist[:-90]


def stat_map(stats_resp, home_id):
    """{'home': {...}, 'away': {...}} mit Zahlen."""
    out = {"home": {}, "away": {}}
    for t in stats_resp:
        side = "home" if t["team"]["id"] == home_id else "away"
        for s in t.get("statistics", []):
            out[side][s["type"]] = fnum(s["value"]) if s["value"] is not None else None
    return out


def model(minute, gh, ga, S, fid=None):
    """Erwartete Resttore aus Spielzeit, Live-Statistik, Druck der letzten Minuten und Spielstand."""
    minute = max(1, min(minute, 120))
    end = 95 if minute < 90 else minute + 4
    cum = lambda t: t + 0.3 * t * t / 90          # später im Spiel fallen mehr Tore
    frac = max(0.0, (cum(end) - cum(minute)) / cum(95))
    h, a = S["home"], S["away"]
    g = lambda d, k: d.get(k) or 0
    parts, notes = [], []
    # Ausgangspunkt: Teamstärke aus den Vorab-Quoten (sonst Liga-Schnitt)
    prior = None
    if fid is not None:
        try:
            prior = pre_prior(fid)
        except Exception:
            prior = None
    if prior and 0.8 <= prior["lh"] + prior["la"] <= 5.5:
        base = prior["lh"] + prior["la"]
        prior_share = prior["lh"] / base
        notes.append(f"Vorab-Stärke ({prior['src'] or 'Quoten'}): {de(prior['lh'], 1)} : {de(prior['la'], 1)} Tore/90")
    else:
        prior, base, prior_share = None, LIGA_TORE, 0.53
    k_b = base / LIGA_TORE                           # Erwartung für dieses Spiel relativ zum Schnitt
    xg_h, xg_a = h.get("expected_goals"), a.get("expected_goals")
    if xg_h is not None and xg_a is not None:
        rate = (xg_h + xg_a) / minute * 90
        parts.append((rate / base, 0.5))
        notes.append(f"xG {de(xg_h)} : {de(xg_a)}")
    sot = g(h, "Shots on Goal") + g(a, "Shots on Goal")
    if minute >= 10:
        parts.append(((sot / minute * 90) / (8.5 * k_b), 0.35))
        shots = g(h, "Total Shots") + g(a, "Total Shots")
        parts.append(((shots / minute * 90) / (24 * k_b ** 0.5), 0.1))
        box = g(h, "Shots insidebox") + g(a, "Shots insidebox")
        if box:
            parts.append(((box / minute * 90) / (15 * k_b ** 0.7), 0.15))
    mo = momentum(fid, minute, S)
    if mo:
        dd, win = mo["d"], mo["win"]
        if dd["home"]["xg"] is not None and dd["away"]["xg"] is not None:
            parts.append((((dd["home"]["xg"] + dd["away"]["xg"]) / win * 90) / base, 0.35))
        parts.append((((dd["home"]["sot"] + dd["away"]["sot"]) / win * 90) / (8.5 * k_b), 0.25))
        notes.append(f"Druck letzte {win} Min.: Torschüsse {dd['home']['sot']:.0f}:{dd['away']['sot']:.0f}"
                     + (f", xG {de(dd['home']['xg'])}:{de(dd['away']['xg'])}" if dd["home"]["xg"] is not None and dd["away"]["xg"] is not None else ""))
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
        sh.append((poss / 100, 0.15))
    if g(h, "Shots insidebox") + g(a, "Shots insidebox") > 0:
        sh.append((g(h, "Shots insidebox") / (g(h, "Shots insidebox") + g(a, "Shots insidebox")), 0.15))
    if g(h, "Corner Kicks") + g(a, "Corner Kicks") >= 4:
        sh.append((g(h, "Corner Kicks") / (g(h, "Corner Kicks") + g(a, "Corner Kicks")), 0.05))
    if mo:
        dh, da = mo["d"]["home"], mo["d"]["away"]
        if dh["xg"] is not None and da["xg"] is not None and dh["xg"] + da["xg"] > 0.1:
            sh.append((dh["xg"] / (dh["xg"] + da["xg"]), 0.35))
        elif dh["sot"] + da["sot"] > 0:
            sh.append((dh["sot"] / (dh["sot"] + da["sot"]), 0.25))
    share = prior_share
    if sh:
        w = sum(x[1] for x in sh)
        live_share = sum(x[0] * x[1] for x in sh) / w
        wp = (0.55 - 0.25 * min(minute, 90) / 90) if prior else 0.4   # Vorab-Stärke zählt am Anfang mehr
        share = wp * prior_share + (1 - wp) * (0.5 + (live_share - 0.5) * 0.8)
    # Spielstand: wer knapp hinten liegt, drückt am Ende; bei 2+ Toren Vorsprung wird es ruhiger
    diff = gh - ga
    if minute >= 65 and abs(diff) == 1:
        tempo *= 1.08
        share += -0.05 if diff > 0 else 0.05
        notes.append("knapper Spielstand – der Verlierer drückt")
    if prior and minute >= 60 and diff != 0:
        trail_share = prior_share if diff < 0 else 1 - prior_share
        if trail_share >= 0.6:                         # der Favorit liegt hinten -> noch mehr Druck
            tempo *= 1.05
            share += 0.03 if diff < 0 else -0.03
            notes.append("Favorit liegt hinten – macht Druck")
    if minute >= 60 and abs(diff) >= 2:
        tempo *= 0.9
        notes.append("klarer Vorsprung – Spiel wird oft ruhiger")
    tempo = min(max(tempo, 0.5), 1.8)
    share = min(max(share, 0.1), 0.9)
    lam = base * frac * tempo
    rh, ra = int(g(h, "Red Cards")), int(g(a, "Red Cards"))
    lh = lam * share * (0.75 ** rh) * (1.2 ** ra)
    la = lam * (1 - share) * (0.75 ** ra) * (1.2 ** rh)
    if rh or ra:
        notes.append(f"Rote Karten {rh}:{ra}")
    o = outcome(lh, la, gh, ga)
    record_snap(fid, minute, S)
    shots_all = g(h, "Total Shots") + g(a, "Total Shots")
    pts = (minute >= 30) + (shots_all >= 10) + (xg_h is not None and xg_a is not None) + (mo is not None)
    sicher = "hoch" if pts >= 3 else "mittel" if pts == 2 else "niedrig"
    return {"lh": lh, "la": la, "lam": lh + la, "o": o, "p0": o["tot"][0], "tempo": tempo, "share": share,
            "g": gh + ga, "notes": notes, "sot": sot, "mo": mo, "sicher": sicher, "base": base, "prior": prior}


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
    if re.search(r"next goal|which team will score|team to score next", mk) and not re.search(r"half", mk):
        lam = m.get("lam") or 0
        if not lam:
            return None
        p1 = 1 - m["p0"]
        if v in ("home", "1") or v.startswith("home"):
            return m["lh"] / lam * p1
        if v in ("away", "2") or v.startswith("away"):
            return m["la"] / lam * p1
        if re.search(r"no ?goal|none|neither|^no$", v):
            return m["p0"]
        return None
    if re.search(r"fulltime result|match winner|1x2", mk) and not re.search(r"half", mk):
        return {"home": o["pH"], "draw": o["pD"], "away": o["pA"], "1": o["pH"], "x": o["pD"], "2": o["pA"]}.get(v)
    return None


def model_ht(minute, gh, ga, m):
    """Resttore bis zur Pause: gleiches Tempo/Anteil wie das Live-Modell, nur bis Minute 47."""
    minute = max(1, min(minute, 46))
    cum = lambda t: t + 0.3 * t * t / 90
    frac = max(0.0, (cum(47) - cum(minute)) / cum(95))
    lam = m.get("base", LIGA_TORE) * frac * m["tempo"]
    sh = m["lh"] / m["lam"] if m["lam"] else 0.53
    lh, la = lam * sh, lam * (1 - sh)
    o = outcome(lh, la, gh, ga)
    return {"lh": lh, "la": la, "lam": lam, "o": o, "g": gh + ga, "p0": o["tot"][0]}


HT_RX = r"1st half|first half|half ?time|halftime|1st-half"


def is_ht(name):
    n = norm(name)
    return bool(re.search(HT_RX, n)) and not re.search(r"2nd|second", n)


def ht_plain(name):
    """1.-HZ-Markt -> gleichwertiger Name fürs Ganzspiel-Modell."""
    n = norm(name)
    if re.search(r"team|corner|card|asian|exact|correct|handicap|odd/even|\bht/ft\b|half time/full time|full ?time", n):
        return None
    if re.search(r"both teams", n):
        return "Both Teams Score"
    if re.search(r"double", n):
        return "Double Chance"
    if re.search(r"over/under|goals|total", n):
        return "Over/Under"
    if re.search(r"winner|result|1x2", n):
        return "Match Winner"
    return None


# ---------------- Auswertung ----------------
NAMES = {"home": "1 (Heim)", "draw": "X", "away": "2 (Auswärts)", "home/draw": "1X", "draw/away": "X2", "home/away": "12", "yes": "Ja", "no": "Nein", "over": "Über", "under": "Unter", "no goal": "Kein Tor", "1": "1 (Heim)", "2": "2 (Auswärts)"}
MARKET_DE = [(r"next goal|which team will score|team to score next", "Nächstes Tor"), (r"fulltime result|match winner", "Endergebnis 1X2"), (r"double", "Doppelte Chance"), (r"both teams", "Beide treffen"),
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


def judge(t, minute, ht=False):
    r, y, g = [], [], []
    q = t["q"]
    if Q_MIN <= q <= Q_MAX:
        g.append("Quote im Zielbereich")
    elif q < Q_MIN:
        y.append("Quote unter 1,70")
    elif q <= 2.2:
        y.append("Quote über 2,50")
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
    if ht:
        if minute >= 42:
            r.append(f"Minute {minute} – kurz vor der Pause")
        elif minute < 20:
            y.append(f"Minute {minute} – 1. HZ erst ab Minute 20")
        else:
            g.append(f"Minute {minute} passt für 1. HZ")
    elif minute >= MIN_STOP:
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


def analyse(odds_resp, m, minute, pin=None, m_ht=None):
    tips = []
    if not odds_resp:
        return tips
    for bet in odds_resp[0].get("odds", []):
        name = bet.get("name", "")
        hz = is_ht(name)
        if hz:
            plain = ht_plain(name)
            if m_ht is None or plain is None:
                continue
        elif not re.search(r"next goal|which team will score|team to score next|fulltime result|match winner|double|both teams|over/under|match goals", norm(name)) or re.search(r"half|team|corner|card|asian|1st|2nd", norm(name)):
            continue
        else:
            plain = name
        mm = m_ht if hz else m
        vals = [v for v in bet.get("values", []) if not v.get("suspended") and fnum(v.get("odd")) and fnum(v.get("odd")) > 1]
        # nach Linie gruppieren (Über/Unter 2,5 …)
        groups = {}
        for v in vals:
            groups.setdefault(str(v.get("handicap") or ""), []).append(v)
        for hcp, grp in groups.items():
            qs = [fnum(v["odd"]) for v in grp]
            s = sum(1 / q for q in qs)
            dc = re.search(r"double", norm(plain)) is not None
            full = (len(grp) >= 3 and dc and 1.85 < s < 2.7) or (not dc and len(grp) >= 2 and 0.95 < s < 1.4)
            base = s / 2 if dc else s
            ng_mk = re.search(NG_RX, norm(plain)) is not None
            two_way = ng_mk and not any(re.search(r"no ?goal|none|neither|^no$", norm(v["value"])) for v in grp)
            for v in grp:
                q = fnum(v["odd"])
                p_mk = (1 / q) / base if full else (1 / q) / 1.06
                pm = p_model(mm, plain, v["value"], v.get("handicap"))
                if two_way and pm is not None and (1 - mm["p0"]) > 0.01:
                    pm = pm / (1 - mm["p0"])   # Markt ohne „kein Tor“: Chance, WENN noch ein Tor fällt
                if pm is not None and (pm > 0.995 or pm < 0.005):
                    continue   # Markt schon entschieden (z. B. Über 0,5 bei 1:0)
                mkt = ("1. HZ " if hz else "") + market_de(plain)
                lab = label(v["value"], None if mkt == "Nächstes Tor" else v.get("handicap"))
                pin_p = pin.get((mkt, lab)) if pin and not hz else None
                t = {"markt": mkt, "auswahl": lab, "q": q, "margin": (base - 1) * 100 if full else None,
                     "p_market": p_mk, "p_model": pm, "value": (pm * q - 1) * 100 if pm is not None else None,
                     "pin_value": (pin_p * q - 1) * 100 if pin_p else None, "main": v.get("main"), "hz": hz}
                if q < Q_HIDE:
                    continue
                t["lvl"], t["why_bad"], t["why_good"] = judge(t, minute, hz)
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
header[data-testid="stHeader"],[data-testid="stToolbar"],#MainMenu,footer{display:none!important}
.lg-hero{margin:4vh auto 0;max-width:440px;background:linear-gradient(160deg,#1B1410 0%,#2E1D12 55%,#5A2A10 100%);border-radius:22px;
 padding:28px 24px 22px;color:#F6EEE6;box-shadow:0 18px 40px rgba(34,26,20,.28);position:relative;overflow:hidden}
.lg-hero:after{content:"";position:absolute;right:-60px;top:-60px;width:220px;height:220px;border-radius:50%;
 background:radial-gradient(circle,rgba(255,170,90,.35),rgba(255,170,90,0) 70%)}
.lg-badge{width:56px;height:56px;border-radius:16px;background:#B4501A;display:grid;place-items:center;box-shadow:0 6px 16px rgba(180,80,26,.45)}
.lg-title{font-family:var(--d);font-weight:700;font-size:2.5rem;line-height:1;margin:16px 0 6px;letter-spacing:.01em}
.lg-sub{color:#D9C9BA;font-size:1rem;line-height:1.45;margin:0}
.lg-feat{display:flex;flex-wrap:wrap;gap:8px;margin-top:16px}
.lg-feat span{font-size:.8rem;font-weight:600;padding:6px 10px;border-radius:999px;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.14);color:#F6EEE6}
.lg-form-title{font-family:var(--d);font-weight:700;font-size:1.35rem;color:var(--ink);margin:22px auto 2px;max-width:440px}
.lg-hint{max-width:440px;margin:10px auto 0;text-align:center;color:var(--mut);font-size:.8rem}
/* --- App-Kopf --- */
.ap-head{display:flex;align-items:center;gap:12px;background:linear-gradient(160deg,#1B1410 0%,#2E1D12 60%,#5A2A10 100%);color:#F6EEE6;
 border-radius:18px;padding:14px 16px;margin:.2rem 0 12px;box-shadow:0 10px 26px rgba(34,26,20,.22)}
.ap-head .t{font-family:var(--d);font-weight:700;font-size:1.65rem;line-height:1}
.ap-head .s{color:#D9C9BA;font-size:.82rem;margin-top:3px}
.ap-head .r{margin-left:auto;text-align:right;font-size:.78rem;color:#D9C9BA}
.ap-head .r b{display:block;font-family:var(--d);font-size:1.25rem;color:#fff}
.ap-dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#3DDC84;margin-right:5px;box-shadow:0 0 0 3px rgba(61,220,132,.25)}
/* --- Segment-Schalter (Radio) --- */
div[data-testid="stRadio"] div[role="radiogroup"]{display:flex;flex-wrap:nowrap;gap:4px;background:#fff;border:1px solid var(--line);border-radius:14px;padding:4px;width:100%}
div[data-testid="stRadio"] div[role="radiogroup"]>label{flex:1;justify-content:center;margin:0!important;padding:9px 6px;border-radius:10px;cursor:pointer;min-height:40px}
div[data-testid="stRadio"] div[role="radiogroup"]>label>div:first-child{display:none!important}
div[data-testid="stRadio"] div[role="radiogroup"]>label p{font-weight:600;font-size:.95rem;color:var(--mut);margin:0;white-space:nowrap}
div[data-testid="stRadio"] div[role="radiogroup"]>label:has(input:checked){background:var(--ink)}
div[data-testid="stRadio"] div[role="radiogroup"]>label:has(input:checked) p{color:#fff}
/* Segment-Schalter (neuere Streamlit-Version) */
[data-testid="stRadio"],[data-testid="stRadio"]>div{width:100%!important}
[data-testid="stRadioGroup"]{display:flex!important;flex-wrap:nowrap!important;gap:4px!important;background:#fff;border:1px solid var(--line);border-radius:14px;padding:4px;width:100%}
[data-testid="stRadioGroup"]>div{flex:1;display:flex}
[data-testid="stRadioOption"]{flex:1;justify-content:center;padding:9px 6px!important;border-radius:10px;cursor:pointer;min-height:40px;margin:0!important}
[data-testid="stRadioOption"]>div>div:first-child:not([data-testid]){display:none!important}
[data-testid="stRadioOption"] p{font-weight:600;font-size:.95rem;color:var(--mut);margin:0;white-space:nowrap}
[data-testid="stRadioOption"][data-selected="true"]{background:var(--ink)}
[data-testid="stRadioOption"][data-selected="true"] p{color:#fff!important}
[data-testid="stTab"]{padding:8px 10px!important;border-radius:10px!important;white-space:nowrap}
[data-testid="stTab"] p{font-size:.9rem!important;font-weight:600!important;color:var(--mut)}
[data-testid="stTab"][aria-selected="true"]{background:var(--acc)!important}
[data-testid="stTab"][aria-selected="true"] p{color:#fff!important}
.stTabs [role="tablist"]{gap:4px!important;background:#fff;border:1px solid var(--line)!important;border-radius:14px;padding:4px!important;overflow-x:auto;border-bottom:1px solid var(--line)!important}
.react-aria-SelectionIndicator{display:none!important}
/* --- Reiter --- */
.stTabs [data-baseweb="tab-list"]{gap:4px;background:#fff;border:1px solid var(--line);border-radius:14px;padding:4px;overflow-x:auto}
.stTabs [data-baseweb="tab"]{height:auto;padding:9px 12px;border-radius:10px;white-space:nowrap}
.stTabs [data-baseweb="tab"] p{font-family:"Barlow",sans-serif!important;font-size:.95rem!important;font-weight:600!important;color:var(--mut)}
.stTabs [aria-selected="true"]{background:var(--acc)}
.stTabs [aria-selected="true"] p{color:#fff!important}
.stTabs [data-baseweb="tab-highlight"],.stTabs [data-baseweb="tab-border"]{display:none}
/* --- Spalten auch am Handy nebeneinander --- */
[data-testid="stHorizontalBlock"]{flex-wrap:nowrap!important;gap:.6rem!important}
[data-testid="stHorizontalBlock"]>div{min-width:0!important}
/* --- Ausklapper, Auswahl, Buttons --- */
[data-testid="stExpander"] details{background:#fff;border:1px solid var(--line)!important;border-radius:14px}
[data-testid="stExpander"] summary p{font-weight:600}
div[data-baseweb="select"]>div{background:#fff!important;border-radius:12px!important;border-color:var(--line)!important;min-height:46px}
.stButton>button:not([kind="primary"]){background:#fff;border:1px solid var(--line);border-radius:12px;font-weight:600;color:var(--ink);min-height:44px}
.stButton>button:not([kind="primary"]):hover{border-color:var(--acc);color:var(--acc)}
[data-testid="stWidgetLabel"] p{font-size:.8rem!important;text-transform:uppercase;letter-spacing:.06em;color:var(--mut)!important;font-weight:600}
.wr-card{box-shadow:0 2px 10px rgba(34,26,20,.05)}
/* --- Übersicht-Karten --- */
.oc .oc-top{display:flex;align-items:center;gap:8px;font-size:.8rem;color:var(--mut)}
.oc-min{background:var(--ink);color:#fff;border-radius:7px;padding:2px 8px;font-weight:700;font-family:var(--d);font-size:.95rem}
.oc-lg{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.oc-tag{border-radius:7px;padding:2px 8px;font-weight:700;font-size:.72rem;text-transform:uppercase;letter-spacing:.04em}
.oc-tag.go{background:var(--goodbg,#E8F5EC);color:var(--good)}.oc-tag.no{background:var(--badbg,#FBEAEA);color:var(--bad)}
.oc-score{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:10px;margin:8px 0 10px;font-family:var(--d);font-weight:700;font-size:1.2rem;line-height:1.1}
.oc-score .h{color:var(--h)}.oc-score .a{color:var(--a);text-align:right}.oc-score b{font-size:1.7rem;color:var(--ink)}
.oc-tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}
.oc-tiles>div{background:#F5F3F0;border-radius:10px;padding:7px 8px;min-width:0}
.oc-tiles span{display:block;font-size:.68rem;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);font-weight:600}
.oc-tiles b{display:block;font-size:1.02rem;line-height:1.2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.oc-tiles small{display:block;font-size:.72rem;color:var(--mut)}
.oc-hz{margin-top:8px;padding:6px 9px;border-radius:9px;background:rgba(180,80,26,.08);font-size:.88rem}
.oc-barlab{display:flex;justify-content:space-between;font-size:.72rem;margin-top:3px;gap:6px}
.oc-barlab span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.oc-more{margin-top:8px;border-top:1px solid var(--line);padding-top:6px}
.oc-more summary{cursor:pointer;font-weight:600;font-size:.88rem;color:var(--acc);list-style:none}
.oc-more summary::-webkit-details-marker{display:none}
/* --- Leerer Zustand --- */
.es{background:#fff;border:1px solid var(--line);border-radius:16px;padding:26px 18px;text-align:center;margin:12px 0}
.es .i{width:64px;height:64px;border-radius:50%;background:var(--midbg);display:grid;place-items:center;margin:0 auto 10px;font-size:30px}
.es .t{font-family:var(--d);font-weight:700;font-size:1.4rem;color:var(--ink)}
.es .x{color:var(--mut);font-size:.92rem;margin-top:4px}
.ko{display:flex;gap:10px;align-items:center;padding:9px 0;border-top:1px solid var(--line)}
.ko .tm{font-family:var(--d);font-weight:700;font-size:1.05rem;min-width:46px;color:var(--acc)}
.ko .lg{font-size:.78rem;color:var(--mut)}
div[data-testid="stForm"]{max-width:440px;margin:0 auto;background:var(--card);border:1px solid var(--line)!important;border-radius:16px;padding:18px 18px 10px}
div[data-testid="stForm"] .stButton>button,div[data-testid="stFormSubmitButton"]>button{background:var(--acc)!important;border-color:var(--acc)!important;color:#fff!important;
 font-weight:700;font-size:1.05rem;min-height:50px;border-radius:12px;width:100%}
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
.wr-status.warn{background:#FBF1DC;color:#8A5A00;font-weight:500}
.wr-status.good{background:#E8F5EC;color:var(--good)}
.wr-card table td,.wr-card table th{padding:7px 6px;border-top:1px solid var(--line);vertical-align:top}
.wr-stat{display:grid;grid-template-columns:3em minmax(0,1fr) 3em;gap:8px;align-items:center;margin:8px 0;font-variant-numeric:tabular-nums}
.wr-stat .n{font-weight:700}.wr-stat .n:last-child{text-align:right}
.wr-stat .bar{display:grid;grid-template-columns:1fr 1fr;gap:3px}.wr-stat .bar small{grid-column:1/-1;text-align:center;color:var(--mut);font-size:.8rem}
.wr-stat .l,.wr-stat .r{height:9px;border-radius:5px;background:var(--line);position:relative;overflow:hidden}
.wr-fm{display:inline-grid;place-items:center;width:24px;height:24px;border-radius:6px;color:#fff;font-weight:700;font-size:.8rem;margin-right:4px}
.stTabs [data-baseweb="tab"] p{font-family:var(--d)!important;font-size:1.2rem;font-weight:700}
.wr-stat .l i{position:absolute;right:0;top:0;bottom:0;background:var(--h)}.wr-stat .r i{position:absolute;left:0;top:0;bottom:0;background:var(--a)}
</style>
"""


def H(x):
    return html.escape(str(x))


AMP = {"go": "Setzen", "small": "Nur klein", "no": "Finger weg"}


def tip_card(t, k, bank, qlab="Live-Quote"):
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
        f'<div class="wr-q">{de(t["q"])}<small>{H(qlab)}</small></div>'
        '<div class="wr-chips">'
        f'<div><span>Statistik</span><b>{stat_txt}</b></div>'
        f'<div><span>Markt</span><b>{de(t["p_market"] * 100, 0)} %</b></div>'
        f'<div><span>Marge</span><b class="{mc}">{marge_txt}</b></div>'
        f'<div><span>Value</span><b class="{vc}">{val_txt}</b></div>'
        f'<div><span>Faire Quote</span><b>{de(1 / p)}</b></div>'
        f'<div><span>Einsatz</span><b>{stake_txt}</b></div>'
        f'</div><ul>{reasons}</ul></div>'
    )


def over_p(mm, line):
    k = math.floor(line - mm["g"])
    return 1.0 if k < 0 else 1 - sum(mm["o"]["tot"][: k + 1])


def ht_card(mh, home, away, live_min=None):
    o = mh["o"]
    p1 = 1 - mh["p0"]
    nh = mh["lh"] / mh["lam"] * p1 * 100 if mh["lam"] else 0
    na = mh["la"] / mh["lam"] * p1 * 100 if mh["lam"] else 0
    if live_min is None:
        regel = "Regel: 1.-HZ-Wetten live erst ab Minute 20 prüfen, ab Minute 42 nicht mehr."
        big_txt = "Chance auf mindestens 1 Tor in der 1. Halbzeit"
    else:
        regel = ("🟢 Fenster offen (Minute 20–41)" if 20 <= live_min < 42 else
                 "🔴 Zu spät – ab Minute 42 keine 1.-HZ-Wette" if live_min >= 42 else
                 f"🟡 Noch {20 - live_min} Min. warten – 1. HZ erst ab Minute 20")
        big_txt = "Chance auf noch ein Tor bis zur Pause"
    return ('<div class="wr-card" style="border-top:4px solid var(--acc)">'
            '<div class="wr-h2" style="margin-top:0">⏱️ 1. Halbzeit</div>'
            f'<div class="wr-big">{de(p1 * 100, 0)} %</div>'
            f'<div class="wr-small">{big_txt} · faire Quote {de(1 / p1) if p1 > 0.01 else "–"}</div>'
            '<div class="wr-kpis">'
            f'<div><span>Erwartete Tore bis Pause</span><b>{de(mh["lam"], 2)}</b></div>'
            f'<div><span>HZ 1 / X / 2</span><b>{de(o["pH"] * 100, 0)} / {de(o["pD"] * 100, 0)} / {de(o["pA"] * 100, 0)} %</b></div>'
            f'<div><span>HZ Über 0,5 / 1,5</span><b>{de(over_p(mh, 0.5) * 100, 0)} / {de(over_p(mh, 1.5) * 100, 0)} %</b></div>'
            f'<div><span>HZ Beide treffen</span><b>{de(o["btts"] * 100, 0)} %</b></div>'
            '</div>'
            f'<div class="wr-bar"><i style="width:{nh:.1f}%;background:var(--h)"></i><i style="width:{mh["p0"] * 100:.1f}%;background:var(--line)"></i><i style="width:{na:.1f}%;background:var(--a)"></i></div>'
            f'<div class="wr-small">Nächstes Tor vor der Pause: {H(home)} {de(nh, 0)} % · keins {de(mh["p0"] * 100, 0)} % · {H(away)} {de(na, 0)} %</div>'
            f'<p class="wr-small"><b>{H(regel)}</b></p></div>')


def rank_block(title, tips, bank, qlab=lambda t: "Live-Quote", empty="Kein Tipp erfüllt deine Regeln – auslassen.", sub=""):
    good = [t for t in tips if t["lvl"] != "no"]
    no = [t for t in tips if t["lvl"] == "no"]
    head = f'<div class="wr-h2">{title}</div>' + sub + (f'<div class="wr-status bad">{empty}</div>' if not good else "")
    st.markdown(head + "".join(tip_card(t, k, bank, qlab(t)) for k, t in enumerate(good[:8], 1)), unsafe_allow_html=True)
    if no:
        with st.expander(f"🔴 {len(no)}× Finger weg anzeigen – {title}"):
            st.markdown("".join(tip_card(t, 0, bank, qlab(t)) for t in no), unsafe_allow_html=True)


def stat_tips(m, minute=None, gh=0, ga=0, mh=None, home="Heim", away="Auswärts"):
    """Tipps nur aus der Statistik: Chance, faire Quote, Mindestquote (+5 %)."""
    o, g = m["o"], m["g"]
    tot = o["tot"]
    c = []
    add = lambda mk, aus, p, hz=False: c.append({"markt": mk, "auswahl": aus, "p": p, "hz": hz})
    if minute is None:   # vor dem Spiel
        for line in (1.5, 2.5, 3.5):
            k = int(line)
            add("Über/Unter", f"Über {de(line, 1)}", 1 - sum(tot[: k + 1]))
            add("Über/Unter", f"Unter {de(line, 1)}", sum(tot[: k + 1]))
    else:
        add("Über/Unter", f"Über {de(g + 0.5, 1)} (noch ein Tor)", 1 - tot[0])
        add("Über/Unter", f"Über {de(g + 1.5, 1)}", 1 - tot[0] - tot[1])
        add("Über/Unter", f"Unter {de(g + 1.5, 1)}", tot[0] + tot[1])
        add("Über/Unter", f"Unter {de(g + 2.5, 1)}", sum(tot[:3]))
        lam = m["lam"] or 1
        add("Nächstes Tor", home, m["lh"] / lam * (1 - m["p0"]))
        add("Nächstes Tor", away, m["la"] / lam * (1 - m["p0"]))
    add("Endergebnis", "1 (Heim)", o["pH"])
    add("Endergebnis", "X", o["pD"])
    add("Endergebnis", "2 (Auswärts)", o["pA"])
    add("Doppelte Chance", "1X", o["pH"] + o["pD"])
    add("Doppelte Chance", "X2", o["pD"] + o["pA"])
    add("Doppelte Chance", "12", o["pH"] + o["pA"])
    if not (gh >= 1 and ga >= 1):
        add("Beide treffen", "Ja", o["btts"])
        add("Beide treffen", "Nein", 1 - o["btts"])
    if mh:
        hg = mh["g"]
        add("1. HZ Über/Unter", f"Über {de(hg + 0.5, 1)}", 1 - mh["p0"], True)
        add("1. HZ Über/Unter", f"Unter {de(hg + 1.5, 1)}", mh["o"]["tot"][0] + mh["o"]["tot"][1], True)
        add("1. HZ Ergebnis", "X", mh["o"]["pD"], True)
    out = []
    for t in c:
        p = min(max(t["p"], 0.001), 0.999)
        t["p"], t["fair"], t["min_q"] = p, 1 / p, 1.05 / p
        t["lvl"], t["why_bad"], t["why_good"] = judge_stat(t, minute, m.get("sicher", "mittel"))
        out.append(t)
    order = {"go": 0, "small": 1, "no": 2}
    # Beste zuerst: Ampel, dann nah an deinem Zielbereich (Chance 60–72 %), dann höhere Chance
    out.sort(key=lambda t: (order[t["lvl"]], abs(t["p"] - 0.66), -t["p"]))
    return out


def judge_stat(t, minute, sicher):
    r, y, g = [], [], []
    p, mq = t["p"], t["min_q"]
    if mq < Q_MIN:
        y.append(f"sehr wahrscheinlich ({de(p * 100, 0)} %), aber die Quote liegt meist unter 1,40")
    elif mq <= Q_MAX:
        g.append(f"Chance {de(p * 100, 0)} % – Mindestquote {de(mq)} passt zu deinem Plan")
    elif p >= 0.5:
        y.append(f"Chance nur {de(p * 100, 0)} % – unter deinem 60-%-Ziel")
    else:
        r.append(f"Chance nur {de(p * 100, 0)} %")
    if sicher == "niedrig":
        y.append("Datenlage dünn (früh im Spiel / wenig Statistik)")
    elif sicher == "hoch":
        g.append("Datenlage gut")
    if minute is not None:
        if t["hz"]:
            if minute >= 42:
                r.append(f"Minute {minute} – kurz vor der Pause")
            elif minute < 20:
                y.append("1. HZ erst ab Minute 20")
        elif minute >= MIN_STOP:
            r.append(f"Minute {minute} – letzte 5 Minuten")
        elif minute < MIN_FROM:
            y.append(f"Minute {minute} – erst ab Minute 55 setzen")
        elif minute > MIN_TO:
            y.append(f"Minute {minute} – nach 80 nur klein")
    lvl = "no" if r else "small" if y else "go"
    return lvl, r + y, g


def stat_card(t, k, bank):
    reasons = "".join(f'<li class="{"r" if t["lvl"] == "no" else "y"}">{H(x)}</li>' for x in t["why_bad"]) + "".join(f'<li class="g">{H(x)}</li>' for x in t["why_good"])
    num_html = f'<span class="wr-no">{k}</span>' if k else ""
    stake_txt = de(bank_stake(t["lvl"], bank)) + " €" if t["lvl"] != "no" else "–"
    return (f'<div class="wr-tip {t["lvl"]}"><h4>{num_html}<span class="wr-amp {t["lvl"]}">{AMP[t["lvl"]]}</span>{H(t["markt"])}: <b>{H(t["auswahl"])}</b></h4>'
            f'<div class="wr-q">{de(t["p"] * 100, 0)} %<small>Chance (Statistik)</small></div>'
            '<div class="wr-chips">'
            f'<div><span>Faire Quote</span><b>{de(t["fair"])}</b></div>'
            f'<div><span>Mindestquote</span><b class="g">{de(t["min_q"])}</b></div>'
            f'<div><span>Einsatz</span><b>{stake_txt}</b></div></div>'
            f'<div class="wr-small" style="grid-column:1/-1">Nur setzen, wenn deine Quote mindestens <b>{de(t["min_q"])}</b> ist.</div>'
            f'<ul>{reasons}</ul></div>')


def stat_block(tips, bank, sicher, title="📊 Statistik-Tipps (ohne Quoten)"):
    good = [t for t in tips if t["lvl"] != "no" and 0.5 <= t["p"] <= 0.92][:6]
    rest = [t for t in tips if t not in good and t["p"] >= 0.5]
    st.markdown(f'<div class="wr-h2">{title}</div><p class="wr-small">Nur aus Statistik gerechnet · Datenlage: <b>{H(sicher)}</b> · '
                'Mindestquote = faire Quote + 5 %. Liegt deine Quote darunter: nicht setzen.</p>'
                + ("".join(stat_card(t, k, bank) for k, t in enumerate(good, 1)) if good else '<div class="wr-status bad">Kein Statistik-Tipp passt gerade zu deinen Regeln.</div>'),
                unsafe_allow_html=True)
    if rest:
        with st.expander(f"Weitere {len(rest)} Wetten mit Chance ab 50 %"):
            st.markdown("".join(stat_card(t, 0, bank) for t in rest), unsafe_allow_html=True)


LOGO_SVG = ('<svg width="32" height="32" viewBox="0 0 32 32" fill="none"><circle cx="16" cy="16" r="13" stroke="#fff" stroke-width="2.4"/>'
            '<path d="M16 9.5l5.2 3.8-2 6.1h-6.4l-2-6.1z" fill="#fff"/><path d="M16 3v6.5M27.6 12.2l-6.4 1.1M23.8 26.4l-4.8-7M8.2 26.4l4.8-7M4.4 12.2l6.4 1.1" '
            'stroke="#fff" stroke-width="2" stroke-linecap="round"/></svg>')


def login_screen():
    st.markdown(
        '<div class="lg-hero">'
        f'<div class="lg-badge">{LOGO_SVG}</div>'
        '<div class="lg-title">Live-Analyse</div>'
        '<p class="lg-sub">Live-Statistik, faire Quoten und Value-Check – mit Ampel nach deinen Regeln.</p>'
        '<div class="lg-feat"><span>⚽ Fußball live</span><span>🏀 Basketball</span><span>💎 Value</span><span>📒 Wett-Tagebuch</span></div>'
        '</div><div class="lg-form-title">Anmelden</div>', unsafe_allow_html=True)
    with st.form("login", clear_on_submit=False):
        pw = st.text_input("Passwort", type="password", placeholder="Dein Passwort", label_visibility="collapsed")
        go = st.form_submit_button("Anmelden →", use_container_width=True)
    if go:
        if pw == PASSWORT:
            st.session_state["ok"] = True
            st.rerun()
        st.markdown('<div class="lg-hint" style="color:var(--bad);font-weight:600">Falsches Passwort – bitte noch einmal versuchen.</div>', unsafe_allow_html=True)
    st.markdown('<div class="lg-hint">🔒 Privater Zugang · Statistik ist keine Garantie · Wetten ab 18</div>', unsafe_allow_html=True)


def ui():
    st.markdown(CSS, unsafe_allow_html=True)
    if PASSWORT and st.session_state.get("ok") is not True:
        login_screen()
        st.stop()
    try:
        from zoneinfo import ZoneInfo
        _now = datetime.now(ZoneInfo("Europe/Berlin"))
    except Exception:
        _now = datetime.now()
    _wd = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][_now.weekday()]
    st.markdown(f'<div class="ap-head"><div class="lg-badge" style="width:44px;height:44px;border-radius:12px">{LOGO_SVG}</div>'
                '<div><div class="t">Live-Analyse</div><div class="s">Statistik · Quoten · Ampel nach deinen Regeln</div></div>'
                f'<div class="r"><b>{_now.strftime("%H:%M")}</b><span class="ap-dot"></span>{_wd}, {_now.strftime("%d.%m.")}</div></div>', unsafe_allow_html=True)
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
            '<p class="wr-small">Quote 1,70–2,50 · Marge ≤ 7 % (über 9 % rot) · Minute 55–80 · Value ≥ 5 % · max. 3 Wetten/Tag · Stopp nach 3 Verlusten · keine Kombis</p>'
            f'<p class="wr-small">API-Football übrig heute: {left}{odds_left}</p>', unsafe_allow_html=True)
    bank = st.session_state.get("bank", 100.0)

    sport = st.radio("Sportart", ["⚽ Fußball", "🏀 Basketball"], horizontal=True, key="sport", label_visibility="collapsed")
    if sport.startswith("🏀"):
        basketball_ui(bank)
        return

    if st.session_state.get("detail_fid"):
        detail_page(bank)
        return

    if st.session_state.get("pre_detail"):
        pre_detail_page(bank)
        return

    tab_tip, tab_live, tab_pre, tab_bets = st.tabs(["🎯 Tipps", "● Live", "Vorab", "Wetten"])
    with tab_tip:
        tips_tab(bank)
    with tab_bets:
        sub_b, sub_test, sub_acc = st.tabs(["📒 Wetten", "🤖 Test-Bot", "🎯 Genauigkeit"])
        with sub_b:
            bets_tab(bank)
        with sub_test:
            test_tab()
        with sub_acc:
            accuracy_tab()
    with tab_live:
        overview_tab(bank)
    with tab_pre:
        pre_overview_tab(bank)


def live_tab(bank):

    suche = st.text_input("Team suchen (leer = alle Live-Spiele)", placeholder="z. B. Werder", key="live_suche")
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    if suche.strip():
        q = toks(suche)
        fx = [f for f in fx if any(w in norm(f["teams"]["home"]["name"] + " " + f["teams"]["away"]["name"]) for w in q)]
    if not fx:
        st.markdown('<div class="wr-card"><b>Gerade kein passendes Live-Spiel.</b><p class="wr-small">Probier es, wenn Spiele laufen – z. B. Bundesliga samstags ab 15:30 Uhr.</p></div>', unsafe_allow_html=True)
        return
    fx.sort(key=lambda f: (0 if MIN_FROM <= (f["fixture"]["status"].get("elapsed") or 0) <= MIN_TO else 1, f["league"]["name"]))
    labels = [f"{f['teams']['home']['name']} {f['goals']['home']}:{f['goals']['away']} {f['teams']['away']['name']} · {f['fixture']['status'].get('elapsed') or 0}' · {f['league']['name']}" for f in fx]
    i = st.selectbox(f"{len(fx)} Live-Spiele (Minute 55–80 zuerst)", range(len(fx)), format_func=lambda k: labels[k], key="live_spiel")
    f = fx[i]
    fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
    gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]

    if st.button("Analysieren", type="primary", use_container_width=True, key="live_btn"):
        st.session_state["live_fid"] = fid
    if st.session_state.get("live_fid") != fid:
        st.markdown('<p class="wr-small">Jede Analyse braucht 2 Abfragen (Statistik + Quoten). Gratis: 100 am Tag.</p>', unsafe_allow_html=True)
        return

    with st.spinner("Hole Statistik und Live-Quoten …"):
        try:
            S = stat_map(fixture_stats(fid), f["teams"]["home"]["id"])
            od = live_odds(fid) if st.session_state.get("live_odds_on") else []
        except Exception as e:
            st.error(f"Fehler beim Laden: {e}")
            return
        pin = {}
        if ODDS_KEY and st.session_state.get("live_odds_on"):
            try:
                pin = pinnacle_map(home, away)
            except Exception:
                pin = {}
    m = model(minute, gh, ga, S, fid)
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
    short = f["fixture"]["status"].get("short")
    first_half = short == "1H" or (short in (None, "LIVE") and minute <= 45)
    mh = model_ht(minute, gh, ga, m) if first_half else None
    if mh:
        st.markdown(ht_card(mh, home, away, minute), unsafe_allow_html=True)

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

    stat_block(stat_tips(m, minute, gh, ga, mh, home, away), bank, m["sicher"])
    if not m["mo"]:
        st.markdown('<p class="wr-small">💡 Tipp: Analysiere dasselbe Spiel nach 8–10 Minuten noch mal – dann rechnet die App den <b>Druck der letzten Minuten</b> mit ein.</p>', unsafe_allow_html=True)
    if not st.toggle("📈 Zusätzlich mit Buchmacher-Quoten vergleichen", value=False, key="live_odds_on"):
        return
    tips = analyse(od, m, minute, pin, mh)
    if not od:
        st.markdown('<div class="wr-status bad">Für dieses Spiel gibt es gerade keine Live-Quoten (Markt gesperrt oder Liga nicht abgedeckt). Die Prognose oben gilt trotzdem.</div>', unsafe_allow_html=True)
        return
    hz_tips = [t for t in tips if t.get("hz")]
    if mh:
        rank_block("1. Halbzeit – Rangliste", hz_tips, bank, empty="Keine 1.-HZ-Quote erfüllt deine Regeln." if hz_tips else "Gerade keine 1.-HZ-Quoten im Angebot.")
    rank_block("Rangliste (ganzes Spiel)" if mh else "Rangliste", [t for t in tips if not t.get("hz")], bank)
    st.markdown('<p class="wr-small">Quote vor dem Setzen in deiner App prüfen. Die Statistik-Chance ist ein Modell, keine Garantie. Wetten ab 18.</p>', unsafe_allow_html=True)



# ---------------- Vorab-Spiele (heute / morgen) ----------------
TOP_LIGEN = [78, 79, 39, 140, 135, 61, 2, 3, 848, 88, 94, 81, 40]   # BL, 2.BL, PL, LaLiga, SerieA, Ligue1, CL, EL, Conference, Eredivisie, Portugal, DFB-Pokal, Championship
PRE_MARKETS = {"match winner": "Endergebnis 1X2", "goals over/under": "Über/Unter", "both teams score": "Beide treffen", "double chance": "Doppelte Chance"}


def berlin_today(offset=0):
    from datetime import timedelta
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Europe/Berlin"))
    except Exception:
        now = datetime.now(timezone.utc)
    return (now + timedelta(days=offset)).strftime("%Y-%m-%d")


@st.cache_data(ttl=1800, show_spinner=False)
def fixtures_by_date(date):
    return af_get("/fixtures", date=date, timezone="Europe/Berlin")


@st.cache_data(ttl=3600, show_spinner=False)
def predictions(fid):
    r = af_get("/predictions", fixture=fid)
    return r[0] if r else {}


@st.cache_data(ttl=900, show_spinner=False)
def prematch_odds(fid):
    r = af_get("/odds", fixture=fid)
    return r[0].get("bookmakers", []) if r else []


@st.cache_data(ttl=3600, show_spinner=False)
def injuries(fid):
    return af_get("/injuries", fixture=fid)


HT_SHARE = 0.44   # ca. 44 % aller Tore fallen in der 1. Halbzeit


def ht_share(team, kind):
    """Anteil der Tore (geschossen/kassiert) in Minute 0–45 laut Saison, sonst None."""
    try:
        mins = team["league"]["goals"][kind]["minute"]
    except (KeyError, TypeError):
        return None
    tot = [fnum((v or {}).get("total")) or 0 for v in (mins or {}).values()]
    first = [fnum((mins.get(k) or {}).get("total")) or 0 for k in ("0-15", "16-30", "31-45")]
    if sum(tot) < 6:
        return None
    return min(max(sum(first) / sum(tot), 0.25), 0.65)


def pre_model(pred):
    """Erwartete Tore aus den Saison-Schnitten: Heim zu Hause, Gast auswärts."""
    def avg(team, kind, where):
        try:
            return fnum(team["league"]["goals"][kind]["average"][where])
        except (KeyError, TypeError):
            return None
    th, ta = pred.get("teams", {}).get("home", {}), pred.get("teams", {}).get("away", {})
    hf = avg(th, "for", "home") or avg(th, "for", "total")
    ha = avg(th, "against", "home") or avg(th, "against", "total")
    af = avg(ta, "for", "away") or avg(ta, "for", "total")
    aa = avg(ta, "against", "away") or avg(ta, "against", "total")
    base = LIGA_TORE / 2
    lh = ((hf if hf else base * 1.1) + (aa if aa else base * 1.1)) / 2
    la = ((af if af else base * 0.9) + (ha if ha else base * 0.9)) / 2
    # Form der letzten 5 Spiele (25 %) und etwas zum Ligaschnitt ziehen (Zufall in kleinen Stichproben)
    def l5(team, kind):
        try:
            return fnum(team["last_5"]["goals"][kind]["average"])
        except (KeyError, TypeError):
            return None
    f_hf, f_ha, f_af, f_aa = l5(th, "for"), l5(th, "against"), l5(ta, "for"), l5(ta, "against")
    if None not in (f_hf, f_aa):
        lh = 0.75 * lh + 0.25 * (f_hf + f_aa) / 2
    if None not in (f_af, f_ha):
        la = 0.75 * la + 0.25 * (f_af + f_ha) / 2
    lh = 0.85 * lh + 0.15 * base * 1.08
    la = 0.85 * la + 0.15 * base * 0.92
    lh, la = min(max(lh, 0.2), 4.0), min(max(la, 0.2), 4.0)
    o = outcome(lh, la, 0, 0)
    def played(team):
        try:
            return int(team["league"]["fixtures"]["played"]["total"] or 0)
        except (KeyError, TypeError, ValueError):
            return 0
    n_pl = min(played(th), played(ta))
    known = all(x is not None for x in (hf, ha, af, aa))
    sicher = "hoch" if known and n_pl >= 10 and f_hf is not None else "mittel" if known and n_pl >= 5 else "niedrig"
    def mix(a, b):
        xs = [x for x in (a, b) if x is not None]
        return (sum(xs) / len(xs) * 0.7 + HT_SHARE * 0.3) if xs else HT_SHARE
    sh_h, sh_a = mix(ht_share(th, "for"), ht_share(ta, "against")), mix(ht_share(ta, "for"), ht_share(th, "against"))
    lh1, la1 = lh * sh_h, la * sh_a
    o1 = outcome(lh1, la1, 0, 0)
    ht = {"lh": lh1, "la": la1, "lam": lh1 + la1, "o": o1, "g": 0, "p0": o1["tot"][0], "share": (lh1 + la1) / (lh + la)}
    return {"lh": lh, "la": la, "lam": lh + la, "o": o, "g": 0, "p0": o["tot"][0], "ht": ht,
            "known": known, "sicher": sicher}


PLAIN_KEY = {"Over/Under": "goals over/under", "Match Winner": "match winner", "Both Teams Score": "both teams score", "Double Chance": "double chance"}


def pre_kind(bname):
    """-> (Schlüssel aus PRE_MARKETS, ist 1. HZ) oder (None, False)."""
    if bname in PRE_MARKETS:
        return bname, False
    if is_ht(bname):
        p = ht_plain(bname)
        if p:
            return PLAIN_KEY[p], True
    return None, False


def pre_sel(bet, value):
    """Englischer Wert -> (Auswahl deutsch, Linie für p_model)."""
    v = norm(value)
    if bet == "goals over/under":
        m = re.match(r"(over|under)\s*([\d.]+)", v)
        if not m:
            return None, None
        return f"{'Über' if m.group(1) == 'over' else 'Unter'} {de(float(m.group(2)), 1)}", m.group(2)
    return NAMES.get(v, value), None


def pre_analyse(books, m):
    m1 = m.get("ht")
    """Pro Buchmacher Marge + faire Chance, dann Konsens (Schnitt aller Buchmacher) und beste Quote."""
    sel = {}   # (markt, auswahl) -> dict
    for bk in books:
        for bet in bk.get("bets", []):
            pk, hz = pre_kind(norm(bet.get("name", "")))
            if pk is None or (hz and m1 is None):
                continue
            bname = pk
            groups = {}
            for v in bet.get("values", []):
                q = fnum(v.get("odd"))
                if not q or q <= 1:
                    continue
                aus, line = pre_sel(bname, v.get("value", ""))
                if aus is None:
                    continue
                key = line if bname == "goals over/under" else "x"
                groups.setdefault(key, []).append((aus, line, norm(v.get("value", "")).split(" ")[0], q))
            for key, vals in groups.items():
                need = 2 if bname in ("goals over/under", "both teams score") else 3
                if len(vals) != need:
                    continue
                s = sum(1 / x[3] for x in vals)
                norm_sum = 2.0 if bname == "double chance" else 1.0
                margin = (s / norm_sum - 1) * 100
                for aus, line, raw, q in vals:
                    fair = (1 / q) / s * norm_sum
                    mk_lab = ("1. HZ " if hz else "") + PRE_MARKETS[bname]
                    d = sel.setdefault((mk_lab, aus), {"fairs": [], "best": 0, "book": "", "margin": None, "bet": bname, "raw": raw, "line": line, "hz": hz})
                    d["fairs"].append(fair)
                    if q > d["best"]:
                        d.update(best=q, book=bk.get("name", ""), margin=margin)
    tips = []
    for (markt, aus), d in sel.items():
        q = d["best"]
        if q < Q_HIDE:
            continue
        p_mkt = sum(d["fairs"]) / len(d["fairs"])
        raw = d["raw"] if d["bet"] != "goals over/under" else d["raw"]
        bet_for_model = {"match winner": "Match Winner", "goals over/under": "Goals Over/Under", "both teams score": "Both Teams Score", "double chance": "Double Chance"}[d["bet"]]
        pm = p_model(m1 if d["hz"] else m, bet_for_model, raw if d["bet"] != "goals over/under" else f"{raw} {d['line']}", d["line"])
        t = {"markt": markt, "auswahl": aus, "q": q, "book": d["book"], "margin": d["margin"], "p_market": p_mkt, "p_model": pm,
             "n_books": len(d["fairs"]), "value": (p_mkt * q - 1) * 100 if len(d["fairs"]) >= 2 else None,
             "model_value": (pm * q - 1) * 100 if pm is not None else None, "pin_value": None, "hz": d["hz"]}
        t["lvl"], t["why_bad"], t["why_good"] = judge_pre(t)
        tips.append(t)
    order = {"go": 0, "small": 1, "no": 2}
    tips.sort(key=lambda t: (order[t["lvl"]], -(t["value"] if t["value"] is not None else -99), -t["p_market"]))
    return tips


def judge_pre(t):
    r, y, g = [], [], []
    q = t["q"]
    if Q_MIN <= q <= Q_MAX:
        g.append("Quote im Zielbereich")
    elif q < Q_MIN:
        y.append("Quote unter 1,70")
    elif q <= 2.2:
        y.append("Quote über 2,50")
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
    v = t["value"]
    if v is None:
        y.append("nur 1 Buchmacher – kein Vergleich möglich")
    elif v >= VALUE_MIN:
        g.append(f"Value +{de(v, 1)} % gegen Schnitt von {t['n_books']} Buchmachern")
    elif v >= 0:
        y.append(f"nur +{de(v, 1)} % Value gegen {t['n_books']} Buchmacher – knapp")
    elif v > -5:
        y.append(f"Value {de(v, 1)} % – leicht unter fair")
    else:
        r.append(f"Value {de(v, 1)} % – Quote zu niedrig")
    mv = t["model_value"]
    if mv is not None:
        if mv >= 0:
            g.append(f"Statistik bestätigt ({de(t['p_model'] * 100, 0)} %)")
        elif mv < -8:
            y.append(f"Statistik sieht nur {de(t['p_model'] * 100, 0)} %")
    p = t["p_market"]
    if p < 0.55:
        y.append(f"Chance nur {de(p * 100, 0)} %")
    lvl = "no" if r else "small" if y else "go"
    return lvl, r + y, g


FORM_DE = {"W": ("S", "var(--good)"), "D": ("U", "var(--mid)"), "L": ("N", "var(--bad)")}


def form_html(form):
    form = str(form or "")[-5:]
    if not form:
        return '<span class="wr-small">keine Daten</span>'
    return "".join(f'<span class="wr-fm" style="background:{FORM_DE.get(c, ("?", "var(--mut)"))[1]}">{FORM_DE.get(c, ("?",))[0]}</span>' for c in form)


def team_goals(team, kind, where):
    try:
        return fnum(team["league"]["goals"][kind]["average"][where])
    except (KeyError, TypeError):
        return None


def live_plan(m, home, away):
    o, lam = m["o"], m["lam"]
    out = []
    if lam >= 3.0:
        out.append(f"Torreich erwartet ({de(lam, 1)} Tore). Live ab Minute 55: steht es noch knapp, Über-Linie prüfen.")
    elif lam <= 2.3:
        out.append(f"Torarm erwartet ({de(lam, 1)} Tore). Live: bei 0:0 / 1:0 um Minute 60 eher Unter prüfen.")
    else:
        out.append(f"Normales Torniveau ({de(lam, 1)} Tore). Live entscheidet die Statistik – erst ab Minute 55 schauen.")
    mh = m.get("ht")
    if mh:
        p05 = over_p(mh, 0.5)
        if p05 >= 0.75:
            out.append(f"1. HZ: Tor vor der Pause zu {de(p05 * 100, 0)} % erwartet. Steht es zur Minute 20–30 noch 0:0, Über 0,5 HZ prüfen (Quote steigt dann).")
        elif p05 <= 0.62:
            out.append(f"1. HZ: eher ruhig ({de(p05 * 100, 0)} % für ein Tor vor der Pause). Live eher Unter 1,5 HZ oder HZ-Remis prüfen, nicht Über.")
        else:
            out.append(f"1. HZ: normal ({de(p05 * 100, 0)} % für ein Tor vor der Pause). Erst ab Minute 20 mit Live-Statistik entscheiden.")
    if o["pH"] >= 0.55:
        out.append(f"{home} ist klarer Favorit. Liegt {home} live zurück, wird die Quote auf {home} spannend – aber nur mit guter Statistik.")
    elif o["pA"] >= 0.5:
        out.append(f"{away} ist Favorit. Liegt {away} live zurück, im Live-Reiter prüfen.")
    else:
        out.append("Offenes Spiel – vorab keine klare Richtung, lieber live entscheiden.")
    return out


def pre_tab(bank):
    st.markdown('<p class="wr-small">Spiele, die noch nicht begonnen haben: Form, Tore, Direktvergleich, Ausfälle und die besten Vorab-Quoten mit Ampel.</p>', unsafe_allow_html=True)
    tag = st.radio("Tag", ["Heute", "Morgen"], horizontal=True, label_visibility="collapsed", key="pre_tag")
    date = berlin_today(0 if tag == "Heute" else 1)
    try:
        fx = fixtures_by_date(date)
    except Exception as e:
        st.error(f"Spielplan konnte nicht geladen werden: {e}")
        return
    fx = [f for f in fx if f["fixture"]["status"].get("short") in ("NS", "TBD")]
    if not fx:
        st.markdown('<div class="wr-card"><b>Keine offenen Spiele mehr an diesem Tag.</b><p class="wr-small">Schau bei „Morgen“ oder im Live-Reiter.</p></div>', unsafe_allow_html=True)
        return
    ligen = {}
    for f in fx:
        lg = f["league"]
        ligen[lg["id"]] = f"{lg.get('country', '')} · {lg['name']}"
    ids = sorted(ligen, key=lambda i: (TOP_LIGEN.index(i) if i in TOP_LIGEN else 99, ligen[i]))
    default = [i for i in ids if i in TOP_LIGEN] or ids[:8]
    wahl = st.multiselect("Ligen", ids, default=default, format_func=lambda i: ligen[i], key="pre_ligen")
    suche = st.text_input("Team suchen", placeholder="z. B. Bayern", key="pre_suche")
    fx = [f for f in fx if f["league"]["id"] in wahl] if wahl else fx
    if suche.strip():
        q = toks(suche)
        fx = [f for f in fx if any(w in norm(f["teams"]["home"]["name"] + " " + f["teams"]["away"]["name"]) for w in q)]
    if not fx:
        st.markdown('<div class="wr-card"><b>Kein Spiel passt zur Auswahl.</b></div>', unsafe_allow_html=True)
        return
    fx.sort(key=lambda f: (f["fixture"]["date"], TOP_LIGEN.index(f["league"]["id"]) if f["league"]["id"] in TOP_LIGEN else 99))
    labels = [f"{f['fixture']['date'][11:16]} · {f['teams']['home']['name']} – {f['teams']['away']['name']} · {f['league']['name']}" for f in fx]
    i = st.selectbox(f"{len(fx)} Spiele", range(len(fx)), format_func=lambda k: labels[k], key="pre_spiel")
    f = fx[i]
    fid = f["fixture"]["id"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]

    if st.button("Vorab analysieren", type="primary", use_container_width=True, key="pre_btn"):
        st.session_state["pre_fid"] = fid
    if st.session_state.get("pre_fid") != fid:
        st.markdown('<p class="wr-small">Jede Vorab-Analyse braucht 3 Abfragen (Prognose-Daten, Quoten, Ausfälle). Gratis: 100 am Tag.</p>', unsafe_allow_html=True)
        return

    pre_analysis(f, bank, tag)


def pre_analysis(f, bank, tag=""):
    fid = f["fixture"]["id"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    with st.spinner("Hole Form, Quoten und Ausfälle …"):
        try:
            pred = predictions(fid)
        except Exception as e:
            st.error(f"Fehler beim Laden: {e}")
            return
        try:
            books = prematch_odds(fid)
        except Exception:
            books = []
        try:
            inj = injuries(fid)
        except Exception:
            inj = []

    m = pre_model(pred)
    o = m["o"]
    over25 = 1 - sum(o["tot"][:3])
    over15 = 1 - sum(o["tot"][:2])
    pp = pred.get("predictions", {}) or {}
    pct = pp.get("percent", {}) or {}
    advice = pp.get("advice") or "–"
    st.markdown(
        '<div class="wr-card">'
        f'<div class="wr-game"><span class="h">{H(home)}</span> – <span class="a">{H(away)}</span></div>'
        f'<div class="wr-meta">{H(f["league"].get("country", ""))} · {H(f["league"]["name"])} · <b>{H(f["fixture"]["date"][11:16])} Uhr</b> · {H(tag)}</div>'
        f'<div style="margin-top:12px" class="wr-big">{de(m["lam"], 1)}</div>'
        f'<div class="wr-small">erwartete Tore ({H(home)} {de(m["lh"], 1)} · {H(away)} {de(m["la"], 1)}) aus den Saison-Schnitten</div>'
        '<div class="wr-kpis">'
        f'<div><span>1 / X / 2 (Statistik)</span><b>{de(o["pH"] * 100, 0)} / {de(o["pD"] * 100, 0)} / {de(o["pA"] * 100, 0)} %</b></div>'
        f'<div><span>Über 1,5 / 2,5</span><b>{de(over15 * 100, 0)} / {de(over25 * 100, 0)} %</b></div>'
        f'<div><span>Beide treffen</span><b>{de(o["btts"] * 100, 0)} %</b></div>'
        f'<div><span>API-Prognose 1 / X / 2</span><b>{H(pct.get("home", "–"))} / {H(pct.get("draw", "–"))} / {H(pct.get("away", "–"))}</b></div>'
        '</div>'
        f'<div class="wr-bar"><i style="width:{o["pH"] * 100:.1f}%;background:var(--h)"></i><i style="width:{o["pD"] * 100:.1f}%;background:var(--line)"></i><i style="width:{o["pA"] * 100:.1f}%;background:var(--a)"></i></div>'
        f'<div class="wr-small">API-Tipp: {H(advice)}{"" if m["known"] else " · Saisondaten unvollständig, Modell nutzt Ligaschnitt"}</div>'
        '</div>', unsafe_allow_html=True)

    # Form & Tore
    th, ta = pred.get("teams", {}).get("home", {}), pred.get("teams", {}).get("away", {})
    def row(team, name, where, cls):
        gf, ga = team_goals(team, "for", where), team_goals(team, "against", where)
        ort = "zu Hause" if where == "home" else "auswärts"
        return (f'<div style="margin:8px 0"><b style="color:var({cls})">{H(name)}</b><div style="margin:4px 0">{form_html((team.get("league") or {}).get("form"))}</div>'
                f'<div class="wr-small">Tore {ort}: {de(gf, 1) if gf is not None else "–"} geschossen · {de(ga, 1) if ga is not None else "–"} kassiert pro Spiel</div></div>')
    st.markdown('<div class="wr-h2">Form (letzte 5) & Tore</div><div class="wr-card">' + row(th, home, "home", "--h") + row(ta, away, "away", "--a") + '</div>', unsafe_allow_html=True)

    # Vergleich
    comp = pred.get("comparison", {}) or {}
    labs = [("form", "Form"), ("att", "Angriff"), ("def", "Abwehr"), ("goals", "Tore"), ("h2h", "Direktvergleich"), ("total", "Gesamt")]
    rows = ""
    for k, lab in labs:
        c = comp.get(k) or {}
        a, b = fnum(c.get("home")), fnum(c.get("away"))
        if a is None or b is None:
            continue
        t = (a + b) or 1
        rows += (f'<div class="wr-stat"><span class="n" style="color:var(--h)">{de(a, 0)}</span><div class="bar"><small>{lab}</small>'
                 f'<span class="l"><i style="width:{a / t * 100:.0f}%"></i></span><span class="r"><i style="width:{b / t * 100:.0f}%"></i></span></div>'
                 f'<span class="n" style="color:var(--a)">{de(b, 0)}</span></div>')
    if rows:
        st.markdown(f'<div class="wr-h2">Wer ist besser?</div><div class="wr-card">{rows}<p class="wr-small">Werte in % (Vergleich von API-Football)</p></div>', unsafe_allow_html=True)

    # Direktvergleich
    h2h = sorted(pred.get("h2h", []) or [], key=lambda x: x["fixture"]["date"], reverse=True)[:5]
    if h2h:
        li = "".join(f'<li>{H(x["fixture"]["date"][:10])}: {H(x["teams"]["home"]["name"])} <b>{x["goals"]["home"]}:{x["goals"]["away"]}</b> {H(x["teams"]["away"]["name"])}</li>' for x in h2h)
        tore = [(x["goals"]["home"] or 0) + (x["goals"]["away"] or 0) for x in h2h]
        st.markdown(f'<div class="wr-h2">Direktvergleich</div><div class="wr-card"><ul style="margin:0;padding-left:18px">{li}</ul>'
                    f'<p class="wr-small">Schnitt {de(sum(tore) / len(tore), 1)} Tore · Über 2,5 in {sum(1 for x in tore if x > 2)} von {len(tore)}</p></div>', unsafe_allow_html=True)

    # Ausfälle
    if inj:
        by = {}
        for x in inj:
            by.setdefault(x["team"]["name"], []).append(f'{x["player"]["name"]} ({x["player"].get("reason") or x["player"].get("type") or "?"})')
        txt = "".join(f'<p style="margin:6px 0"><b>{H(tn)}:</b> {H(", ".join(ps))}</p>' for tn, ps in by.items())
        st.markdown(f'<div class="wr-h2">Ausfälle</div><div class="wr-card">{txt}</div>', unsafe_allow_html=True)

    # 1. Halbzeit
    mh = m["ht"]
    st.markdown(ht_card(mh, home, away), unsafe_allow_html=True)
    hz_h2h = [x for x in (pred.get("h2h") or []) if ((x.get("score") or {}).get("halftime") or {}).get("home") is not None]
    hz_h2h = sorted(hz_h2h, key=lambda x: x["fixture"]["date"], reverse=True)[:5]
    extra = f'Anteil 1. HZ an allen Toren laut Saison: {de(mh["share"] * 100, 0)} %'
    if hz_h2h:
        ht_g = [x["score"]["halftime"]["home"] + x["score"]["halftime"]["away"] for x in hz_h2h]
        pausen = ", ".join(f'{x["score"]["halftime"]["home"]}:{x["score"]["halftime"]["away"]}' for x in hz_h2h)
        extra += (f' · Direktvergleich: Pausenstände {pausen}'
                  f' – Tor vor der Pause in {sum(1 for g in ht_g if g > 0)} von {len(ht_g)}')
    st.markdown(f'<p class="wr-small">{H(extra)}</p>', unsafe_allow_html=True)

    # Statistik-Tipps ohne Quoten
    stat_block(stat_tips(m, None, 0, 0, m["ht"], home, away), bank, m["sicher"], "📊 Statistik-Tipps vor dem Spiel (ohne Quoten)")

    # Live-Plan
    st.markdown('<div class="wr-h2">Plan fürs Live-Spiel</div><div class="wr-card"><ul style="margin:0;padding-left:18px">'
                + "".join(f"<li>{H(x)}</li>" for x in live_plan(m, home, away)) + '</ul></div>', unsafe_allow_html=True)

    # Quoten
    if not books:
        st.markdown('<div class="wr-status bad">Für dieses Spiel gibt es (noch) keine Vorab-Quoten bei API-Football. Die Prognose oben gilt trotzdem.</div>', unsafe_allow_html=True)
        return
    tips = pre_analyse(books, m)
    ql = lambda t: f"bei {t['book']}"
    sub = (f'<p class="wr-small">Beste Quote aus {len(books)} Buchmachern · Value = gegen den fairen Schnitt aller Buchmacher. '
           'Zählt zu deinen max. 3 Wetten/Tag.</p>')
    rank_block("Vorab-Rangliste (ganzes Spiel)", [t for t in tips if not t["hz"]], bank, ql,
               "Kein Vorab-Tipp erfüllt deine Regeln – lieber live entscheiden.", sub)
    hz = [t for t in tips if t["hz"]]
    rank_block("Vorab-Rangliste 1. Halbzeit", hz, bank, ql,
               "Kein 1.-HZ-Tipp erfüllt deine Regeln." if hz else "Keine 1.-HZ-Quoten für dieses Spiel.")
    st.markdown('<p class="wr-small">Quote vor dem Setzen in deiner App prüfen – dein Buchmacher kann anders liegen. Statistik ist keine Garantie. Wetten ab 18.</p>', unsafe_allow_html=True)


# ---------------- Scanner: Wer schießt das nächste Tor? ----------------
def scan_one(f, stats_resp=None):
    fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
    gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
    S = stat_map(stats_resp if stats_resp else fixture_stats(fid), f["teams"]["home"]["id"])
    m = model(minute, gh, ga, S, fid)
    p1 = 1 - m["p0"]
    nh = m["lh"] / m["lam"] * p1 if m["lam"] else 0
    na = m["la"] / m["lam"] * p1 if m["lam"] else 0
    short = f["fixture"]["status"].get("short")
    mh = model_ht(minute, gh, ga, m) if (short == "1H" or (short in (None, "LIVE") and minute <= 45)) else None
    has_stats = bool(S["home"] or S["away"])
    return {"f": f, "fid": fid, "minute": minute, "gh": gh, "ga": ga, "S": S, "m": m, "nh": nh, "na": na, "p0": m["p0"],
            "best": max(nh, na), "side": "home" if nh >= na else "away", "mh": mh, "has_stats": has_stats,
            "dom": max(nh, na) / (nh + na) if nh + na > 0 else 0.5, "p1": p1}


def scan_card(r, thr):
    f, S = r["f"], r["S"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    fav = home if r["side"] == "home" else away
    col = "--h" if r["side"] == "home" else "--a"
    sot = lambda side: int(S[side].get("Shots on Goal") or 0)
    xg = lambda side: S[side].get("expected_goals")
    xg_txt = f'xG {de(xg("home"))} : {de(xg("away"))} · ' if xg("home") is not None and xg("away") is not None else ""
    poss = S["home"].get("Ball Possession")
    poss_txt = f'Ballbesitz {de(poss, 0)} % · ' if poss else ""
    hz_txt = f' · Tor bis Pause {de((1 - r["mh"]["p0"]) * 100, 0)} %' if r["mh"] else ""
    lvl = "go" if r["dom"] >= max(thr + 0.05, 0.68) and r["p1"] >= 0.55 else "small"
    tag = "Stark" if lvl == "go" else "Knapp drüber"
    return (f'<div class="wr-tip {lvl}"><h4><span class="wr-amp {lvl}">{tag}</span>{H(home)} <b>{r["gh"]}:{r["ga"]}</b> {H(away)} · {r["minute"]}\'</h4>'
            f'<div class="wr-q" style="color:var({col})">{de(r["dom"] * 100, 0)} %<small>wenn Tor fällt</small></div>'
            f'<div style="grid-column:1/-1">Fällt noch ein Tor ({de(r["p1"] * 100, 0)} %), dann eher durch <b style="color:var({col})">{H(fav)}</b>.</div>'
            '<div class="wr-chips">'
            f'<div><span>Überlegenheit</span><b style="color:var({col})">{de(r["dom"] * 100, 0)} %</b></div>'
            f'<div><span>Noch ein Tor</span><b>{de(r["p1"] * 100, 0)} %</b></div>'
            f'<div><span>Nächstes Tor {H(fav[:12])}</span><b>{de(r["best"] * 100, 0)} %</b></div>'
            f'<div><span>Faire Quote</span><b>{de(1 / r["best"]) if r["best"] > 0.01 else "–"}</b></div></div>'
            f'<div class="wr-bar" style="grid-column:1/-1;margin-top:6px"><i style="width:{r["nh"] * 100:.1f}%;background:var(--h)"></i><i style="width:{r["p0"] * 100:.1f}%;background:var(--line)"></i><i style="width:{r["na"] * 100:.1f}%;background:var(--a)"></i></div>'
            f'<div class="wr-small" style="grid-column:1/-1">{H(home)} {de(r["nh"] * 100, 0)} % · kein Tor {de(r["p0"] * 100, 0)} % · {H(away)} {de(r["na"] * 100, 0)} %</div>'
            f'<div class="wr-small" style="grid-column:1/-1">{H(xg_txt)}Torschüsse {sot("home")} : {sot("away")} · {H(poss_txt)}Tempo {de(r["m"]["tempo"])}×{H(hz_txt)} · {H(f["league"]["name"])}</div></div>')


def scan_tab(bank, kein_tor=False):
    kp = "ng" if kein_tor else "scan"
    intro = ("Sucht Spiele zwischen Minute 60 und 90, in denen wahrscheinlich kein Tor mehr fällt – passend für Unter-Wetten."
             if kein_tor else "Scannt alle passenden Live-Spiele und zeigt, wo ein Team klar das nächste Tor schießen sollte (aus xG, Torschüssen, Ballbesitz, Roten Karten).")
    st.markdown(f'<p class="wr-small">{intro}</p>', unsafe_allow_html=True)
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    if not fx:
        st.markdown('<div class="wr-card"><b>Gerade keine Live-Spiele.</b></div>', unsafe_allow_html=True)
        return
    ligen = {}
    for f in fx:
        lg = f["league"]
        ligen[lg.get("id", lg["name"])] = f"{lg.get('country', '')} · {lg['name']}"
    ids = sorted(ligen, key=lambda i: (TOP_LIGEN.index(i) if i in TOP_LIGEN else 99, ligen[i]))
    default = [i for i in ids if i in TOP_LIGEN]
    alle = st.toggle("Alle Ligen scannen (kostet mehr Abfragen)", value=not default, key=f"{kp}_alle")
    wahl = ids if alle else st.multiselect("Ligen", ids, default=default or ids[:5], format_func=lambda i: ligen[i], key=f"{kp}_ligen")
    if kein_tor:
        thr0 = st.slider("Mindest-Chance, dass kein Tor mehr fällt", 50, 85, 65, step=5, format="%d %%", key=f"{kp}_thr0") / 100
        lo, hi = 60, 90
    else:
        fenster = st.radio("Zeitfenster", ["Minute 55–80 (deine Regel)", "Minute 20–41 (1. HZ)", "Alle Minuten"], key=f"{kp}_fenster")
        thr = st.slider("Mindest-Überlegenheit: Wenn ein Tor fällt, dann zu mindestens … % durch ein Team", 55, 75, 60, step=5, format="%d %%", key=f"{kp}_thr") / 100
        lo, hi = (MIN_FROM, MIN_TO) if fenster.startswith("Minute 55") else (20, 41) if fenster.startswith("Minute 20") else (0, 130)
    cand = [f for f in fx if f["league"].get("id", f["league"]["name"]) in wahl and lo <= int(f["fixture"]["status"].get("elapsed") or 0) <= hi
            and f["fixture"]["status"].get("short") not in ("HT", "BT", "P")]
    st.markdown(f'<p class="wr-small"><b>{len(cand)} Spiele</b> passen · ein Scan kostet ca. {len(cand)} Abfragen · API-Football übrig heute: {H(st.session_state.get("af_left", "?"))}</p>', unsafe_allow_html=True)
    if st.button(f"{'🧊' if kein_tor else '🎯'} {len(cand)} Spiele jetzt scannen", type="primary", use_container_width=True, key=f"{kp}_btn", disabled=not cand):
        res, err = [], 0
        bar = st.progress(0.0, text="Scanne …")
        for k, f in enumerate(cand, 1):
            try:
                res.append(scan_one(f))
            except Exception:
                err += 1
            bar.progress(k / len(cand), text=f"Scanne {k}/{len(cand)} …")
        bar.empty()
        st.session_state[f"{kp}_res"] = res
        st.session_state[f"{kp}_err"] = err
        st.session_state[f"{kp}_time"] = datetime.now(timezone.utc).astimezone().strftime("%H:%M")
        try:
            from zoneinfo import ZoneInfo
            st.session_state[f"{kp}_time"] = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%H:%M")
        except Exception:
            pass
    res = st.session_state.get(f"{kp}_res")
    if res is None:
        st.markdown('<p class="wr-small">Tipp: alle 5 Minuten neu scannen reicht – die Statistik ändert sich nicht jede Sekunde.</p>', unsafe_allow_html=True)
        return
    res = [r for r in res if lo <= r["minute"] <= hi]
    if kein_tor:
        nogoal_results(res, thr0, bank, kp)
        return
    with_stats = [r for r in res if r["has_stats"]]
    dead = [r for r in with_stats if r["p1"] < 0.45]
    with_stats = [r for r in with_stats if r["p1"] >= 0.45]
    if dead:
        st.markdown(f'<p class="wr-small">🧊 {len(dead)} Spiele ausgefiltert – dort fällt wahrscheinlich kein Tor mehr (unter 45 %). Die prüft der Reiter „🏦 Buchmacher“ auf Unter-Chancen.</p>', unsafe_allow_html=True)
    hits = sorted([r for r in with_stats if r["dom"] >= thr], key=lambda r: -(r["dom"] * 0.6 + r["best"] * 0.4))
    rest = sorted([r for r in with_stats if r["dom"] < thr], key=lambda r: -r["dom"])
    nost = [r for r in res if not r["has_stats"]]
    err_txt = f' · {st.session_state.get(f"{kp}_err")} Fehler' if st.session_state.get(f"{kp}_err") else ""
    st.markdown(f'<div class="wr-h2">Treffer: {len(hits)}</div><p class="wr-small">Scan von {H(st.session_state.get(f"{kp}_time", "?"))} Uhr · {len(res)} Spiele geprüft{err_txt}</p>'
                + ("".join(scan_card(r, thr) for r in hits) if hits else '<div class="wr-status bad">Kein Team ist gerade klar überlegen – nichts erzwingen.</div>'),
                unsafe_allow_html=True)
    for r in hits[:6]:
        f = r["f"]
        lab = f'{f["teams"]["home"]["name"]} – {f["teams"]["away"]["name"]}'
        if st.button(f"Quoten prüfen: {lab}", key=f"{kp}_od_{r['fid']}", use_container_width=True):
            st.session_state[f"{kp}_od"] = r["fid"]
        if st.session_state.get(f"{kp}_od") == r["fid"]:
            try:
                od = live_odds(r["fid"])
            except Exception as e:
                st.error(f"Quoten-Fehler: {e}")
                continue
            if not od:
                st.markdown('<div class="wr-status bad">Gerade keine Live-Quoten für dieses Spiel.</div>', unsafe_allow_html=True)
                continue
            tips = analyse(od, r["m"], r["minute"], None, r["mh"])
            nt = [t for t in tips if t["markt"] == "Nächstes Tor"]
            rank_block(f"Nächstes Tor – {H(lab)}", nt, bank, empty="Der Buchmacher bietet „Nächstes Tor“ gerade nicht an oder keine Quote passt." if not nt else "Keine Quote fürs nächste Tor erfüllt deine Regeln.")
            other = [t for t in tips if t["markt"] != "Nächstes Tor" and t["lvl"] != "no"][:3]
            if other:
                st.markdown(f'<div class="wr-h2">Weitere passende Tipps – {H(lab)}</div>' + "".join(tip_card(t, k, bank) for k, t in enumerate(other, 1)), unsafe_allow_html=True)
    if rest:
        with st.expander(f"⚪ {len(rest)} Spiele unklar (unter {int(thr * 100)} %)"):
            st.markdown("".join(f'<p style="margin:6px 0">{H(r["f"]["teams"]["home"]["name"])} {r["gh"]}:{r["ga"]} {H(r["f"]["teams"]["away"]["name"])} · {r["minute"]}\' – '
                                f'Überlegenheit {de(r["dom"] * 100, 0)} % · nächstes Tor {de(r["nh"] * 100, 0)} / kein {de(r["p0"] * 100, 0)} / {de(r["na"] * 100, 0)} %</p>' for r in rest), unsafe_allow_html=True)
    if nost:
        st.markdown(f'<p class="wr-small">{len(nost)} Spiele ohne Live-Statistik übersprungen (kleine Ligen).</p>', unsafe_allow_html=True)
    st.markdown('<p class="wr-small">„Nächstes Tor“ ist schwer vorherzusagen – auch klare Überlegenheit trifft oft nicht. Nur mit guter Quote und Ampel setzen. Wetten ab 18.</p>', unsafe_allow_html=True)


def nogoal_card(r, thr0):
    f, S, m = r["f"], r["S"], r["m"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    line = r["gh"] + r["ga"] + 0.5
    p0 = r["p0"]
    warn = []
    if r["minute"] >= MIN_STOP:
        lvl, tag = "no", "Zu spät"
        warn.append("ab Minute 85 nicht mehr setzen – nur beobachten")
    elif p0 >= thr0 + 0.08:
        lvl, tag = "go", "Sehr ruhig"
    else:
        lvl, tag = "small", "Ruhig"
    rh, ra = int(S["home"].get("Red Cards") or 0), int(S["away"].get("Red Cards") or 0)
    if rh or ra:
        warn.append(f"Rote Karte ({rh}:{ra}) – Spiel kann kippen")
    if m["tempo"] > 1.1:
        warn.append(f"Tempo {de(m['tempo'])}× – eher viel los")
    if abs(r["gh"] - r["ga"]) == 1:
        warn.append("nur 1 Tor Unterschied – der Verlierer drückt am Ende oft")
    if r["gh"] == r["ga"] and r["minute"] < 75:
        warn.append("Unentschieden – beide könnten noch auf Sieg spielen")
    sot = lambda side: int(S[side].get("Shots on Goal") or 0)
    xg = lambda side: S[side].get("expected_goals")
    xg_txt = f'xG {de(xg("home"))} : {de(xg("away"))} · ' if xg("home") is not None and xg("away") is not None else ""
    li = "".join(f'<li class="y">{H(w)}</li>' for w in warn)
    return (f'<div class="wr-tip {lvl}"><h4><span class="wr-amp {lvl}">{tag}</span>{H(home)} <b>{r["gh"]}:{r["ga"]}</b> {H(away)} · {r["minute"]}\'</h4>'
            f'<div class="wr-q" style="color:var(--good)">{de(p0 * 100, 0)} %<small>kein Tor mehr</small></div>'
            '<div class="wr-chips">'
            f'<div><span>Tipp</span><b>Unter {de(line, 1)}</b></div>'
            f'<div><span>Faire Quote</span><b>{de(1 / p0) if p0 > 0.01 else "–"}</b></div>'
            f'<div><span>Resttore erwartet</span><b>{de(m["lam"])}</b></div>'
            f'<div><span>Tempo</span><b>{de(m["tempo"])}×</b></div></div>'
            f'<div class="wr-small" style="grid-column:1/-1">{H(xg_txt)}Torschüsse {sot("home")} : {sot("away")} · {H(f["league"]["name"])}</div>'
            + (f'<ul>{li}</ul>' if li else "") + '</div>')


def nogoal_results(res, thr0, bank, kp="ng"):
    with_stats = [r for r in res if r["has_stats"]]
    hits = sorted([r for r in with_stats if r["p0"] >= thr0], key=lambda r: (r["minute"] >= MIN_STOP, -r["p0"]))
    rest = sorted([r for r in with_stats if r["p0"] < thr0], key=lambda r: -r["p0"])
    st.markdown(f'<div class="wr-h2">🧊 Kein Tor mehr: {len(hits)}</div><p class="wr-small">Scan von {H(st.session_state.get(f"{kp}_time", "?"))} Uhr · {len(res)} Spiele (Minute 60–90) geprüft · '
                'Wette dazu: <b>Unter (aktueller Stand + 0,5)</b> oder „Nächstes Tor: Kein Tor“.</p>'
                + ("".join(nogoal_card(r, thr0) for r in hits) if hits else '<div class="wr-status bad">Gerade kein Spiel ruhig genug – nichts erzwingen.</div>'),
                unsafe_allow_html=True)
    for r in [x for x in hits if x["minute"] < MIN_STOP][:6]:
        f = r["f"]
        lab = f'{f["teams"]["home"]["name"]} – {f["teams"]["away"]["name"]}'
        if st.button(f"Unter-Quote prüfen: {lab}", key=f"{kp}_un_{r['fid']}", use_container_width=True):
            st.session_state[f"{kp}_un"] = r["fid"]
        if st.session_state.get(f"{kp}_un") == r["fid"]:
            try:
                od = live_odds(r["fid"])
            except Exception as e:
                st.error(f"Quoten-Fehler: {e}")
                continue
            if not od:
                st.markdown('<div class="wr-status bad">Gerade keine Live-Quoten für dieses Spiel.</div>', unsafe_allow_html=True)
                continue
            g = r["gh"] + r["ga"]
            want = {f"Unter {de(g + 0.5, 1)}", f"Unter {de(g + 1.5, 1)}"}
            tips = [t for t in analyse(od, r["m"], r["minute"], None, None)
                    if (t["markt"] == "Über/Unter" and t["auswahl"] in want) or (t["markt"] == "Nächstes Tor" and t["auswahl"] == "Kein Tor")]
            rank_block(f"Unter-Tipps – {H(lab)}", tips, bank,
                       empty="Keine Unter-Quote im Angebot oder Quote unter 1,35 (dann lohnt es nicht)." if not tips else "Keine Unter-Quote erfüllt deine Regeln.")
    if rest:
        with st.expander(f"⚪ {len(rest)} Spiele mit Torgefahr (unter {int(thr0 * 100)} % kein Tor)"):
            st.markdown("".join(f'<p style="margin:6px 0">{H(r["f"]["teams"]["home"]["name"])} {r["gh"]}:{r["ga"]} {H(r["f"]["teams"]["away"]["name"])} · {r["minute"]}\' – '
                                f'kein Tor mehr {de(r["p0"] * 100, 0)} %</p>' for r in rest), unsafe_allow_html=True)
    nost = [r for r in res if not r["has_stats"]]
    if nost:
        st.markdown(f'<p class="wr-small">{len(nost)} Spiele ohne Live-Statistik übersprungen.</p>', unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Unter-Quoten sind spät oft unter 1,35 – dann lohnt es nicht. Ein Tor in der Nachspielzeit reicht zum Verlieren. Wetten ab 18.</p>', unsafe_allow_html=True)


# ---------------- Value-Finder: alle Buchmacher gegen Pinnacle ----------------
SHARP = ("pinnacle",)


@st.cache_data(ttl=900, show_spinner=False)
def odds_by_league(league, season, date):
    out, page = [], 1
    while True:
        r = af_get("/odds", league=league, season=season, date=date, timezone="Europe/Berlin", page=page)
        out += r
        # API liefert 10 Spiele pro Seite; weniger = letzte Seite
        if len(r) < 10 or page >= 5:
            return out
        page += 1


def book_markets(bk):
    """{(markt, auswahl): (quote, marge)} für einen Buchmacher, nur vollständige Märkte."""
    res = {}
    for bet in bk.get("bets", []):
        pk, hz = pre_kind(norm(bet.get("name", "")))
        if pk is None:
            continue
        groups = {}
        for v in bet.get("values", []):
            q = fnum(v.get("odd"))
            if not q or q <= 1:
                continue
            aus, line = pre_sel(pk, v.get("value", ""))
            if aus is None:
                continue
            groups.setdefault(line if pk == "goals over/under" else "x", []).append((aus, q))
        for vals in groups.values():
            need = 2 if pk in ("goals over/under", "both teams score") else 3
            if len(vals) != need:
                continue
            ssum = sum(1 / q for _, q in vals)
            nrm = 2.0 if pk == "double chance" else 1.0
            marg = (ssum / nrm - 1) * 100
            for aus, q in vals:
                res[(("1. HZ " if hz else "") + PRE_MARKETS[pk], aus)] = (q, marg, (1 / q) / ssum * nrm)
    return res


def value_game(item, books_ok):
    bks = item.get("bookmakers", [])
    sharp = next((b for b in bks if norm(b.get("name", "")) in SHARP), None)
    per = {b.get("name", ""): book_markets(b) for b in bks}
    ref_name = sharp.get("name") if sharp else None
    out = []
    keys = set().union(*per.values()) if per else set()
    for key in keys:
        if ref_name and key in per.get(ref_name, {}):
            p_fair, src = per[ref_name][key][2], "Pinnacle"
        else:
            fairs = [m[key][2] for n, m in per.items() if key in m]
            if len(fairs) < 4:
                continue
            p_fair, src = sorted(fairs)[len(fairs) // 2], f"Median {len(fairs)} Buchm."
        best = None
        for n, m in per.items():
            if key not in m or n == ref_name or (books_ok and n not in books_ok):
                continue
            q, marg, _ = m[key]
            if best is None or q > best[1]:
                best = (n, q, marg)
        if not best:
            continue
        n, q, marg = best
        if q < Q_HIDE:
            continue
        t = {"markt": key[0], "auswahl": key[1], "q": q, "book": n, "margin": marg, "p_market": p_fair, "p_model": None,
             "value": (p_fair * q - 1) * 100, "src": src, "n_books": sum(1 for m in per.values() if key in m), "hz": key[0].startswith("1. HZ")}
        t["lvl"], t["why_bad"], t["why_good"] = judge_value(t)
        out.append(t)
    return out, ref_name is not None


def judge_value(t):
    r, y, g = [], [], []
    q, v = t["q"], t["value"]
    if Q_MIN <= q <= Q_MAX:
        g.append("Quote im Zielbereich")
    elif q < Q_MIN:
        y.append("Quote unter 1,70")
    elif q <= 2.2:
        y.append("Quote über 2,50")
    else:
        r.append("Quote zu hoch für den 60-%-Plan")
    if v > 25:
        r.append(f"Value +{de(v, 1)} % – zu schön, Quote wohl veraltet oder Fehler")
    elif v >= VALUE_MIN:
        g.append(f"Value +{de(v, 1)} % gegen {t['src']}")
    elif v >= 2:
        y.append(f"nur +{de(v, 1)} % gegen {t['src']} – knapp")
    else:
        r.append(f"Value {de(v, 1)} % – kein Vorteil")
    if t["src"] != "Pinnacle":
        y.append("kein Pinnacle – Vergleich mit Median der Buchmacher (schwächer)")
    if t["margin"] is not None and t["margin"] > MARGE_MAX:
        y.append(f"Buchmacher-Marge {de(t['margin'], 1)} % hoch")
    if t["p_market"] < 0.55:
        y.append(f"faire Chance nur {de(t['p_market'] * 100, 0)} %")
    if t["hz"]:
        y.append("1. HZ – höhere Schwankung")
    lvl = "no" if r else "small" if y else "go"
    return lvl, r + y, g


def value_tab(bank):
    modus = st.radio("Wann?", ["🔴 Live (Quote gegen Live-Statistik)", "📅 Vor dem Spiel (gegen Pinnacle)"], horizontal=False, key="val_modus")
    if modus.startswith("🔴"):
        live_value(bank)
        return
    st.markdown('<p class="wr-small">Vergleicht jede Quote aller Buchmacher mit der fairen Quote von <b>Pinnacle</b> (der schärfste Buchmacher, Marge rausgerechnet). '
                'Liegt eine Quote mindestens 5 % drüber, ist das echter Value – egal welches Team.</p>', unsafe_allow_html=True)
    tag = st.radio("Tag", ["Heute", "Morgen"], horizontal=True, label_visibility="collapsed", key="val_tag")
    date = berlin_today(0 if tag == "Heute" else 1)
    try:
        fx = fixtures_by_date(date)
    except Exception as e:
        st.error(f"Spielplan konnte nicht geladen werden: {e}")
        return
    fx = [f for f in fx if f["fixture"]["status"].get("short") in ("NS", "TBD")]
    ligen = {}
    for f in fx:
        lg = f["league"]
        ligen[lg["id"]] = (f"{lg.get('country', '')} · {lg['name']}", lg.get("season"))
    ids = sorted(ligen, key=lambda i: (TOP_LIGEN.index(i) if i in TOP_LIGEN else 99, ligen[i][0]))
    default = [i for i in ids if i in TOP_LIGEN][:6] or ids[:3]
    wahl = st.multiselect("Ligen (jede Liga kostet 1–2 Abfragen)", ids, default=default, format_func=lambda i: ligen[i][0], key="val_ligen")
    n_games = sum(1 for f in fx if f["league"]["id"] in wahl)
    meine = st.text_input("Meine Buchmacher (optional, mit Komma) – dann nur deren Quoten", placeholder="z. B. Bet365, Bwin, Unibet", key="val_books")
    nur = st.toggle("Nur 1,70–2,50 und grün/gelb zeigen", value=True, key="val_nur")
    st.markdown(f'<p class="wr-small"><b>{n_games} Spiele</b> in {len(wahl)} Ligen · API-Football übrig heute: {H(st.session_state.get("af_left", "?"))}</p>', unsafe_allow_html=True)
    if st.button(f"💎 {n_games} Spiele nach Value durchsuchen", type="primary", use_container_width=True, key="val_btn", disabled=not n_games):
        st.session_state["val_run"] = (date, tuple(wahl))
    if st.session_state.get("val_run") != (date, tuple(wahl)):
        return
    names = {f["fixture"]["id"]: f for f in fx}
    items, err = [], 0
    with st.spinner("Hole Quoten aller Buchmacher …"):
        for lid in wahl:
            try:
                items += odds_by_league(lid, ligen[lid][1], date)
            except Exception:
                err += 1
    want = [norm(x) for x in meine.split(",") if x.strip()]
    tips, with_pin, checked, all_books = [], 0, 0, set()
    for it in items:
        f = names.get(it["fixture"]["id"])
        if not f:
            continue
        all_books |= {b.get("name", "") for b in it.get("bookmakers", [])}
        ok = {b.get("name", "") for b in it.get("bookmakers", []) if any(w in norm(b.get("name", "")) for w in want)} if want else None
        ts, has_pin = value_game(it, ok)
        checked += 1
        with_pin += has_pin
        game = f'{f["teams"]["home"]["name"]} – {f["teams"]["away"]["name"]}'
        for t in ts:
            t["game"], t["time"] = game, f["fixture"]["date"][11:16]
            t["markt"] = f'{t["time"]} {game} · {t["markt"]}'
        tips += ts
    order = {"go": 0, "small": 1, "no": 2}
    tips.sort(key=lambda t: (order[t["lvl"]], -t["value"]))
    good = [t for t in tips if t["lvl"] != "no" and t["value"] >= 2]
    if nur:
        good = [t for t in good if Q_MIN <= t["q"] <= Q_MAX or t["lvl"] == "go"]
    st.markdown(f'<div class="wr-h2">💎 Value-Treffer: {sum(1 for t in good if t["lvl"] == "go")} grün · {sum(1 for t in good if t["lvl"] == "small")} gelb</div>'
                f'<p class="wr-small">{checked} Spiele geprüft · {with_pin} mit Pinnacle-Quote · {len(all_books)} Buchmacher'
                + (f' · {err} Liga-Fehler' if err else "") + '</p>', unsafe_allow_html=True)
    if want and not any(any(w in norm(b) for w in want) for b in all_books):
        st.markdown(f'<div class="wr-status bad">Deine Buchmacher wurden nicht gefunden. Verfügbar: {H(", ".join(sorted(all_books)))}</div>', unsafe_allow_html=True)
    if not good:
        st.markdown('<div class="wr-status bad">Kein Value gefunden. Das ist normal – vor dem Spiel sind die Quoten meist fair. Lieber nichts setzen als irgendwas.</div>', unsafe_allow_html=True)
    else:
        st.markdown("".join(tip_card(t, k, bank, f"bei {t['book']}") for k, t in enumerate(good[:15], 1)), unsafe_allow_html=True)
    if all_books:
        with st.expander("Welche Buchmacher sind dabei?"):
            st.markdown(f'<p class="wr-small">{H(", ".join(sorted(all_books)))}</p>', unsafe_allow_html=True)
    st.markdown('<p class="wr-small">So nutzen: Quote in deiner Buchmacher-App prüfen. Ist sie dort mindestens so hoch wie angezeigt, passt der Value. '
                'Faire Quote = Pinnacle ohne Marge. Wetten ab 18.</p>', unsafe_allow_html=True)


def live_value(bank):
    st.markdown('<p class="wr-small">Scannt alle passenden Live-Spiele: Live-Statistik (xG, Torschüsse, Druck, Spielstand) gegen die Live-Quote. '
                'Value = Chance laut Statistik × Quote − 1. Kostet 2 Abfragen pro Spiel.</p>', unsafe_allow_html=True)
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    if not fx:
        st.markdown('<div class="wr-card"><b>Gerade keine Live-Spiele.</b></div>', unsafe_allow_html=True)
        return
    ligen = {}
    for f in fx:
        lg = f["league"]
        ligen[lg.get("id", lg["name"])] = f"{lg.get('country', '')} · {lg['name']}"
    ids = sorted(ligen, key=lambda i: (TOP_LIGEN.index(i) if i in TOP_LIGEN else 99, ligen[i]))
    default = [i for i in ids if i in TOP_LIGEN] or ids[:5]
    wahl = st.multiselect("Ligen", ids, default=default, format_func=lambda i: ligen[i], key="lv_ligen")
    fenster = st.radio("Zeitfenster", ["Minute 55–80 (deine Regel)", "Minute 20–41 (1. HZ)", "Alle Minuten"], key="lv_fenster")
    lo, hi = (MIN_FROM, MIN_TO) if fenster.startswith("Minute 55") else (20, 41) if fenster.startswith("Minute 20") else (0, 130)
    cand = [f for f in fx if f["league"].get("id", f["league"]["name"]) in wahl and lo <= int(f["fixture"]["status"].get("elapsed") or 0) <= hi
            and f["fixture"]["status"].get("short") not in ("HT", "BT", "P")]
    st.markdown(f'<p class="wr-small"><b>{len(cand)} Spiele</b> passen · Scan kostet ca. {2 * len(cand)} Abfragen · übrig heute: {H(st.session_state.get("af_left", "?"))}</p>', unsafe_allow_html=True)
    if st.button(f"💎 {len(cand)} Live-Spiele nach Value durchsuchen", type="primary", use_container_width=True, key="lv_btn", disabled=not cand):
        found, checked, no_odds, err = [], 0, 0, 0
        bar = st.progress(0.0, text="Scanne …")
        for k, f in enumerate(cand, 1):
            try:
                fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
                gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
                home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
                S = stat_map(fixture_stats(fid), f["teams"]["home"]["id"])
                if not (S["home"] or S["away"]):
                    checked += 1
                    continue
                m = model(minute, gh, ga, S, fid)
                short = f["fixture"]["status"].get("short")
                mh = model_ht(minute, gh, ga, m) if (short == "1H" or (short in (None, "LIVE") and minute <= 45)) else None
                od = live_odds(fid)
                checked += 1
                if not od:
                    no_odds += 1
                    continue
                for t in analyse(od, m, minute, None, mh):
                    if t["value"] is None or t["value"] < 2:
                        continue
                    if m["sicher"] == "niedrig" and t["lvl"] == "go":
                        t["lvl"] = "small"
                        t["why_bad"].append("Datenlage dünn")
                    t["game"] = f"{home} {gh}:{ga} {away}"
                    t["minute"] = minute
                    t["markt"] = f"{minute}' {home} {gh}:{ga} {away} · {t['markt']}"
                    found.append(t)
            except Exception:
                err += 1
            bar.progress(k / len(cand), text=f"Scanne {k}/{len(cand)} …")
        bar.empty()
        order = {"go": 0, "small": 1, "no": 2}
        found.sort(key=lambda t: (order[t["lvl"]], -t["value"]))
        try:
            from zoneinfo import ZoneInfo
            ts = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%H:%M")
        except Exception:
            ts = "?"
        st.session_state["lv_res"] = {"found": found, "checked": checked, "no_odds": no_odds, "err": err, "time": ts}
    res = st.session_state.get("lv_res")
    if not res:
        st.markdown('<p class="wr-small">Tipp: alle 5–10 Minuten neu scannen. Ein Spiel zweimal im Abstand von 8+ Minuten zu scannen, bringt den „Druck der letzten Minuten“ ins Modell.</p>', unsafe_allow_html=True)
        return
    found = res["found"]
    good = [t for t in found if t["lvl"] != "no"]
    one = {}
    for t in good:   # pro Spiel höchstens 2 Tipps, damit nicht ein Spiel die Liste füllt
        one.setdefault(t["game"], [])
        if len(one[t["game"]]) < 2:
            one[t["game"]].append(t)
    good = sorted([t for ts in one.values() for t in ts], key=lambda t: ({"go": 0, "small": 1}[t["lvl"]], -t["value"]))
    st.markdown(f'<div class="wr-h2">💎 Live-Value: {sum(1 for t in good if t["lvl"] == "go")} grün · {sum(1 for t in good if t["lvl"] == "small")} gelb</div>'
                f'<p class="wr-small">Scan von {H(res["time"])} Uhr · {res["checked"]} Spiele geprüft · {res["no_odds"]} ohne Live-Quoten'
                + (f' · {res["err"]} Fehler' if res["err"] else "") + '</p>'
                + ("".join(tip_card(t, k, bank) for k, t in enumerate(good[:12], 1)) if good else
                   '<div class="wr-status bad">Gerade kein Live-Value. Nichts erzwingen – in 5–10 Minuten neu scannen.</div>'),
                unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Live-Quoten ändern sich schnell: vor dem Setzen in deiner App prüfen. Ist deine Quote niedriger, Value neu rechnen '
                '(Chance × Quote − 1). Über +25 % ist meist ein Fehler oder eine veraltete Quote. Wetten ab 18.</p>', unsafe_allow_html=True)


# ---------------- ⚡ Schnell-Check: Team eintippen -> alle Quoten auf Value ----------------
def quick_check(bank):
    st.markdown('<div class="wr-h2" style="margin-top:4px">⚡ Schnell-Check</div>', unsafe_allow_html=True)
    c1, c2 = st.columns([3, 1])
    with c1:
        q = st.text_input("Team eingeben", placeholder="z. B. Bayern", key="qc_q", label_visibility="collapsed")
    with c2:
        go = st.button("Check", type="primary", use_container_width=True, key="qc_btn")
    if go and q.strip():
        st.session_state["qc_active"] = q.strip()
    active = st.session_state.get("qc_active")
    if not active:
        return
    if q.strip() and q.strip() != active:
        return
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    words = toks(active)
    hits = [f for f in fx if any(w in norm(f["teams"]["home"]["name"] + " " + f["teams"]["away"]["name"]) for w in words)]
    if not hits:
        st.markdown(f'<div class="wr-status bad">Kein Live-Spiel mit „{H(active)}“ gefunden. Spiel noch nicht angefangen? Dann im Reiter 📅 Heute schauen.</div>', unsafe_allow_html=True)
        if st.button("Schnell-Check schließen", key="qc_close0"):
            st.session_state["qc_active"] = None
            st.rerun()
        return
    if len(hits) > 1:
        lab = [f"{f['fixture']['status'].get('elapsed') or 0}' {f['teams']['home']['name']} {f['goals']['home']}:{f['goals']['away']} {f['teams']['away']['name']}" for f in hits]
        k = st.selectbox("Mehrere Spiele gefunden", range(len(hits)), format_func=lambda i: lab[i], key="qc_pick")
        f = hits[k]
    else:
        f = hits[0]
    fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
    gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    with st.spinner("Hole Statistik und alle Live-Quoten …"):
        try:
            S = stat_map(fixture_stats(fid), f["teams"]["home"]["id"])
            od = live_odds(fid)
        except Exception as e:
            st.error(f"Fehler beim Laden: {e}")
            return
    m = model(minute, gh, ga, S, fid)
    short = f["fixture"]["status"].get("short")
    mh = model_ht(minute, gh, ga, m) if (short == "1H" or (short in (None, "LIVE") and minute <= 45)) else None
    o = m["o"]
    st.markdown(
        '<div class="wr-card">'
        f'<div class="wr-game"><span class="h">{H(home)}</span> {gh}:{ga} <span class="a">{H(away)}</span></div>'
        f'<div class="wr-meta">{H(f["league"]["name"])} · <b>{minute}\'</b> · Datenlage {H(m["sicher"])}</div>'
        '<div class="wr-kpis">'
        f'<div><span>Noch ein Tor</span><b>{de((1 - m["p0"]) * 100, 0)} %</b></div>'
        f'<div><span>Erwartete Resttore</span><b>{de(m["lam"])}</b></div>'
        f'<div><span>Endstand 1 / X / 2</span><b>{de(o["pH"] * 100, 0)} / {de(o["pD"] * 100, 0)} / {de(o["pA"] * 100, 0)} %</b></div>'
        f'<div><span>Tempo</span><b>{de(m["tempo"])}×</b></div>'
        '</div>'
        + (f'<p class="wr-small">{H(" · ".join(m["notes"]))}</p>' if m["notes"] else "")
        + '</div>', unsafe_allow_html=True)
    if not S["home"] and not S["away"]:
        st.markdown('<div class="wr-status bad">Für dieses Spiel gibt es keine Live-Statistik – Value kann nicht sicher berechnet werden.</div>', unsafe_allow_html=True)
    tips = analyse(od, m, minute, None, mh) if od else []
    tips = [t for t in tips if t["value"] is not None]
    if not od:
        st.markdown('<div class="wr-status bad">Gerade keine Live-Quoten (Markt gesperrt oder Liga nicht abgedeckt). Unten kannst du deine eigene Quote prüfen.</div>', unsafe_allow_html=True)
    else:
        tips.sort(key=lambda t: ({"go": 0, "small": 1, "no": 2}[t["lvl"]], -t["value"]))
        n_val = sum(1 for t in tips if t["value"] >= VALUE_MIN)
        st.markdown(f'<p class="wr-small">{len(tips)} Quoten geprüft · {n_val} mit Value ab +5 %</p>', unsafe_allow_html=True)
        rank_block(f"Alle Quoten nach Value – {H(home)} vs {H(away)}", tips, bank, empty="Keine Quote in diesem Spiel hat gerade Value – nicht setzen.")

    # Meine Quote
    st.markdown('<div class="wr-h2">✍️ Meine Quote prüfen</div>', unsafe_allow_html=True)
    opts = {}
    for t in stat_tips(m, minute, gh, ga, mh, home, away):
        opts[f'{t["markt"]}: {t["auswahl"]}'] = (t["p"], t["hz"])
    keys = list(opts)
    pick = st.selectbox("Wette", keys, key="qc_mine_pick")
    myq = st.number_input("Deine Quote", min_value=1.01, max_value=50.0, value=1.60, step=0.01, format="%.2f", key="qc_mine_q")
    p, hz = opts[pick]
    v = (p * myq - 1) * 100
    t = {"markt": pick.split(": ")[0], "auswahl": pick.split(": ", 1)[1], "q": myq, "margin": None, "p_market": p, "p_model": p,
         "value": v, "pin_value": None, "hz": hz}
    t["lvl"], t["why_bad"], t["why_good"] = judge(t, minute, hz)
    t["why_bad"] = [x for x in t["why_bad"] if not x.startswith("Marge unbekannt")]
    if t["lvl"] == "small" and not t["why_bad"]:
        t["lvl"] = "go"
    st.markdown(tip_card(t, 0, bank, "deine Quote"), unsafe_allow_html=True)
    if st.button("Schnell-Check schließen", key="qc_close"):
        st.session_state["qc_active"] = None
        st.rerun()


# ---------------- 💬 Fragen: KI-Chat zu einem Live-Spiel ----------------
CHAT_SYSTEM = """Du bist ein ehrlicher Fußball-Live-Wett-Analyst. Antworte immer auf Deutsch, kurz, direkt, mit Stichpunkten.
Nutze NUR die Spieldaten unten (Live-Statistik, Modell-Chancen, Quoten). Erfinde keine Fakten (keine Aufstellungen, Verletzungen, News, Spielerstatistiken), die nicht in den Daten stehen – sag dann ehrlich, dass du das nicht weißt.
Regeln des Nutzers: Quote 1,70–2,50; Marge bis 7 % ok, über 9 % nicht wetten; nur Minute 55–80, ab Minute 85 nie; 1. Halbzeit nur Minute 20–41;
Value ab +5 % (Chance × Quote − 1); Einsatz 1–2 % der Bankroll (grün 2 %, gelb 1 %); max. 3 Wetten am Tag; Stopp nach 3 Verlusten; keine Kombiwetten; Ziel ~60 % Trefferquote.
Wenn nach einem Tipp gefragt wird: nenne höchstens 1–2 Wetten, jeweils mit Chance laut Modell, fairer Quote, Mindestquote (faire Quote × 1,05) und Einsatz in Euro. Wenn nichts zu den Regeln passt, sag klar „lieber nicht wetten“.
Erkläre kurz das Warum mit Zahlen aus den Daten (xG, Torschüsse, Druck der letzten Minuten, Tempo, Spielstand).
Versprich nie Gewinne; das Modell ist eine Schätzung. Kein Druck zum Wetten."""


def llm_answer(system, history):
    """history: [{'role': 'user'|'assistant', 'content': str}], letzter Eintrag = user."""
    if CLAUDE_KEY:
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=60,
                          headers={"x-api-key": CLAUDE_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": CLAUDE_MODEL, "max_tokens": 900, "system": system, "messages": history})
        if r.status_code >= 400:
            raise RuntimeError(f"Claude-API {r.status_code}: {r.text[:300]}")
        js = r.json()
        return "".join(b.get("text", "") for b in js.get("content", []) if b.get("type") == "text").strip()
    if GEMINI_KEY:
        import time
        contents = [{"role": "model" if h["role"] == "assistant" else "user", "parts": [{"text": h["content"]}]} for h in history]
        models = [GEMINI_MODEL] + [x for x in ("gemini-flash-lite-latest", "gemini-flash-latest", "gemini-3.5-flash-lite") if x != GEMINI_MODEL]
        last = ""
        for k, mdl in enumerate(models):
            for attempt in range(2):
                try:
                    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent", timeout=60,
                                      headers={"x-goog-api-key": GEMINI_KEY, "content-type": "application/json"},
                                      json={"system_instruction": {"parts": [{"text": system}]}, "contents": contents})
                except requests.RequestException as e:
                    last = str(e)
                    time.sleep(1.5)
                    continue
                if r.status_code in (429, 500, 502, 503, 504):
                    last = f"{mdl}: {r.status_code}"
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if r.status_code == 404:          # Modell gibt es nicht (mehr) -> nächstes
                    last = f"{mdl}: nicht gefunden"
                    break
                if r.status_code in (400, 401, 403) and "key" in r.text.lower():
                    raise RuntimeError("Der Gemini-Key wird nicht akzeptiert. In Streamlit → Settings → Secrets prüfen (eine Zeile, gerade Anführungszeichen).")
                if r.status_code >= 400:
                    raise RuntimeError(f"Gemini-API {r.status_code}: {r.text[:200]}")
                js = r.json()
                parts = ((js.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                txt = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                if txt:
                    return txt + ("" if k == 0 else f"\n\n_(Ersatzmodell {mdl}, weil das Hauptmodell überlastet war)_")
                last = f"{mdl}: leere Antwort"
                break
        raise RuntimeError("Google Gemini ist gerade überlastet (Gratis-Tarif). Bitte in 1–2 Minuten noch mal fragen. "
                           f"[{last}]")
    raise RuntimeError("Kein KI-Key eingetragen.")


def game_context(f, bank, with_odds):
    """Alle Spieldaten als Text für die KI."""
    fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
    gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    S = stat_map(fixture_stats(fid), f["teams"]["home"]["id"])
    m = model(minute, gh, ga, S, fid)
    short = f["fixture"]["status"].get("short")
    mh = model_ht(minute, gh, ga, m) if (short == "1H" or (short in (None, "LIVE") and minute <= 45)) else None
    o = m["o"]
    lam = m["lam"] or 1
    L = [f"SPIEL: {home} (Heim) {gh}:{ga} {away} (Auswärts) · {f['league'].get('country', '')} {f['league']['name']} · Minute {minute} · Status {short}",
         f"BANKROLL: {de(bank)} € → Einsatz grün {de(bank_stake('go', bank))} €, gelb {de(bank_stake('small', bank))} €",
         "LIVE-STATISTIK (Heim : Auswärts):"]
    for k in sorted(set(S["home"]) | set(S["away"])):
        L.append(f"- {k}: {S['home'].get(k)} : {S['away'].get(k)}")
    if not (S["home"] or S["away"]):
        L.append("- keine Live-Statistik verfügbar")
    L += ["MODELL (Statistik):",
          f"- erwartete Resttore {de(lam)}, Tempo {de(m['tempo'])}×, Datenlage {m['sicher']}",
          f"- noch ein Tor {de((1 - m['p0']) * 100, 0)} %, kein Tor mehr {de(m['p0'] * 100, 0)} %",
          f"- nächstes Tor: {home} {de(m['lh'] / lam * (1 - m['p0']) * 100, 0)} %, {away} {de(m['la'] / lam * (1 - m['p0']) * 100, 0)} %",
          f"- Endstand: 1 {de(o['pH'] * 100, 0)} %, X {de(o['pD'] * 100, 0)} %, 2 {de(o['pA'] * 100, 0)} %, beide treffen {de(o['btts'] * 100, 0)} %",
          f"- Gesamttore-Verteilung (weitere Tore 0/1/2/3+): " + " / ".join(de(x * 100, 0) + " %" for x in (o["tot"][0], o["tot"][1], o["tot"][2], 1 - sum(o["tot"][:3])))]
    if m["notes"]:
        L.append("- Hinweise: " + "; ".join(m["notes"]))
    if mh:
        L.append(f"- 1. Halbzeit: Tor bis Pause {de((1 - mh['p0']) * 100, 0)} %, HZ 1/X/2 {de(mh['o']['pH'] * 100, 0)}/{de(mh['o']['pD'] * 100, 0)}/{de(mh['o']['pA'] * 100, 0)} %")
    L.append("STATISTIK-TIPPS (Chance · faire Quote · Mindestquote · Ampel):")
    for t in stat_tips(m, minute, gh, ga, mh, home, away)[:12]:
        L.append(f"- {t['markt']}: {t['auswahl']} · {de(t['p'] * 100, 0)} % · {de(t['fair'])} · {de(t['min_q'])} · {AMP[t['lvl']]}")
    if with_odds:
        od = live_odds(fid)
        tips = [t for t in analyse(od, m, minute, None, mh) if t["value"] is not None] if od else []
        if tips:
            L.append("LIVE-QUOTEN (Quote · Value · Marge · Ampel · Gründe):")
            for t in tips[:20]:
                L.append(f"- {t['markt']}: {t['auswahl']} @ {de(t['q'])} · Value {de(t['value'], 1)} % · Marge {de(t['margin'], 1) if t['margin'] is not None else '?'} % · {AMP[t['lvl']]} · {'; '.join(t['why_bad'][:2])}")
        else:
            L.append("LIVE-QUOTEN: keine verfügbar")
    return "\n".join(L)


def chat_tab(bank):
    if not (CLAUDE_KEY or GEMINI_KEY):
        st.markdown(
            '<div class="wr-card"><b>Für den Chat braucht die App einen KI-Schlüssel.</b>'
            '<ol style="margin:8px 0 0;padding-left:18px">'
            '<li><b>Gratis:</b> aistudio.google.com öffnen → mit Google anmelden → <b>Get API key</b> → Key kopieren.</li>'
            '<li>Streamlit: deine App → ⋮ → <b>Settings → Secrets</b> → neue Zeile:<br><code>GEMINI_API_KEY = "dein-key"</code> → <b>Save</b>.</li>'
            '<li>Oder mit Claude (kostet wenige Cent pro Frage): Key von console.anthropic.com als <code>ANTHROPIC_API_KEY = "…"</code> eintragen.</li>'
            '</ol></div>', unsafe_allow_html=True)
        return
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    if not fx:
        st.markdown('<div class="wr-card"><b>Gerade keine Live-Spiele.</b></div>', unsafe_allow_html=True)
        return
    suche = st.text_input("Spiel suchen", placeholder="z. B. Bayern", key="chat_suche")
    if suche.strip():
        w = toks(suche)
        fx = [f for f in fx if any(x in norm(f["teams"]["home"]["name"] + " " + f["teams"]["away"]["name"]) for x in w)] or fx
    fx = sorted(fx, key=lambda f: (f["league"].get("id") not in TOP_LIGEN, -(f["fixture"]["status"].get("elapsed") or 0)))
    lab = [f"{f['fixture']['status'].get('elapsed') or 0}' {f['teams']['home']['name']} {f['goals']['home']}:{f['goals']['away']} {f['teams']['away']['name']} · {f['league']['name']}" for f in fx]
    i = st.selectbox("Live-Spiel", range(len(fx)), format_func=lambda k: lab[k], key="chat_spiel")
    f = fx[i]
    fid = f["fixture"]["id"]
    with_odds = st.toggle("Live-Quoten mitschicken (1 Abfrage mehr)", value=True, key="chat_odds")
    chats = st.session_state.setdefault("chats", {})
    hist = chats.setdefault(fid, [])
    st.markdown(f'<p class="wr-small">KI: {"Claude" if CLAUDE_KEY else "Gemini"} · Jede Frage holt die aktuellen Spieldaten neu.</p>', unsafe_allow_html=True)
    quick = None
    cols = st.columns(3)
    for c, (lbl, qtext) in zip(cols, [("Was soll ich wetten?", "Was soll ich jetzt wetten? Gibt es Value nach meinen Regeln?"),
                                      ("Fällt noch ein Tor?", "Fällt noch ein Tor und wer schießt es eher?"),
                                      ("Wer ist besser?", "Welches Team ist gerade besser und warum?")]):
        if c.button(lbl, key=f"chat_q_{lbl}", use_container_width=True):
            quick = qtext
    for h in hist:
        with st.chat_message(h["role"]):
            st.markdown(h["content"])
    frage = st.chat_input("Frag etwas zu diesem Spiel …", key="chat_input") or quick
    if frage:
        with st.chat_message("user"):
            st.markdown(frage)
        with st.chat_message("assistant"):
            with st.spinner("Analysiere …"):
                try:
                    ctx = game_context(f, bank, with_odds)
                    msgs = (hist + [{"role": "user", "content": frage}])[-10:]
                    while msgs and msgs[0]["role"] != "user":
                        msgs = msgs[1:]
                    ans = llm_answer(CHAT_SYSTEM + "\n\nAKTUELLE SPIELDATEN:\n" + ctx, msgs) or "(keine Antwort)"
                except Exception as e:
                    ans = f"⚠️ Fehler: {e}"
            st.markdown(ans)
        hist += [{"role": "user", "content": frage}, {"role": "assistant", "content": ans}]
    if hist and st.button("Chat leeren", key="chat_clear"):
        chats[fid] = []
        st.rerun()
    st.markdown('<p class="wr-small">Die KI kennt nur die Live-Daten dieses Spiels – keine News oder Aufstellungen. Quote vor dem Setzen prüfen. Wetten ab 18.</p>', unsafe_allow_html=True)


# ---------------- 🏠 Übersicht: läuft beim Öffnen automatisch ----------------
def ov_card(r, with_l5=False, compact=False):
    f, S = r["f"], r["S"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    minute = r["minute"]
    fenster = MIN_FROM <= minute <= MIN_TO
    badge = ('<span class="oc-tag go">Wettfenster</span>' if fenster else
             '<span class="oc-tag no">zu spät</span>' if minute >= MIN_STOP else "")
    head = (f'<div class="oc-top"><span class="oc-min">{minute}\'</span><span class="oc-lg">{H(f["league"]["name"])}</span>{badge}</div>'
            f'<div class="oc-score"><span class="h">{H(home)}</span><b>{r["gh"]}:{r["ga"]}</b><span class="a">{H(away)}</span></div>')
    if not r["has_stats"]:
        return (f'<div class="wr-card oc">{head}<p class="wr-small" style="margin:6px 0 0">Keine Live-Statistik – auf der Spielseite gibt es nur '
                'eine Schätzung aus den Quoten vor dem Spiel.</p></div>')
    m = r["m"]
    lam = m["lam"] or 1
    sh = m["lh"] / lam if m["lam"] else 0.5
    p1, nh, na = r["p1"], r["nh"], r["na"]
    icon = "🔥" if p1 >= 0.65 else "⚽" if p1 >= 0.5 else "🧊"
    tor_col = "var(--good)" if p1 >= 0.65 else "var(--bad)" if p1 < 0.35 else "var(--ink)"
    nx_team, nx_p = (home, nh) if nh >= na else (away, na)
    nx_col = "var(--h)" if nh >= na else "var(--a)"
    favp = max(sh, 1 - sh)
    fav, fav_col = (home, "var(--h)") if sh >= 0.5 else (away, "var(--a)")
    besser = (f'<b style="color:{fav_col}">{H(fav)}</b><small>{"klar" if favp >= 0.65 else "etwas" if favp >= 0.57 else "gleich"} · {de(favp * 100, 0)} %</small>'
              if favp >= 0.57 else '<b>ausgeglichen</b><small>beide ähnlich</small>')
    nxt = (f'<b style="color:{nx_col}">{H(nx_team)}</b><small>{de(nx_p * 100, 0)} % · fair {de(1 / nx_p) if nx_p > 0.01 else "–"}</small>'
           if p1 >= 0.35 else '<b>–</b><small>kaum noch Tore</small>')
    tiles = (f'<div class="oc-tiles"><div><span>Noch ein Tor</span><b style="color:{tor_col}">{icon} {de(p1 * 100, 0)} %</b>'
             f'<small>{"sehr wahrscheinlich" if p1 >= 0.65 else "eher ja" if p1 >= 0.5 else "eher nicht" if p1 >= 0.35 else "wohl keins"}</small></div>'
             f'<div><span>Nächstes Tor</span>{nxt}</div><div><span>Besser</span>{besser}</div></div>')
    hz = ""
    mh = r.get("mh")
    if mh:
        ph = 1 - mh["p0"]
        lamh = mh["lam"] or 1
        hh, ha_ = mh["lh"] / lamh * ph, mh["la"] / lamh * ph
        win = ("HZ-Fenster" if 20 <= minute <= 41 else "zu spät" if minute >= 42 else "ab Min. 20")
        hz = (f'<div class="oc-hz">⏱️ <b>1. HZ:</b> Tor noch {de(ph * 100, 0)} %'
              + (f' · eher <b>{H(home if hh >= ha_ else away)}</b>' if ph >= 0.25 else "") + f' <span class="wr-small">({win})</span></div>')
    elif f["fixture"]["status"].get("short") == "HT":
        hz = '<div class="oc-hz">⏱️ Halbzeitpause</div>'
    sot = lambda side: int(S[side].get("Shots on Goal") or 0)
    xg_h, xg_a = S["home"].get("expected_goals"), S["away"].get("expected_goals")
    stats = " · ".join(x for x in [f'xG {de(xg_h)}:{de(xg_a)}' if xg_h is not None and xg_a is not None else "",
                                   f'aufs Tor {sot("home")}:{sot("away")}', f'Tempo {de(m["tempo"])}×',
                                   "Druck zuletzt ✓" if m.get("mo") else ""] if x)
    bar = (f'<div class="wr-bar" style="margin-top:10px"><i style="width:{nh * 100:.1f}%;background:var(--h)"></i>'
           f'<i style="width:{r["p0"] * 100:.1f}%;background:var(--line)"></i><i style="width:{na * 100:.1f}%;background:var(--a)"></i></div>'
           f'<div class="oc-barlab"><span style="color:var(--h)">{H(home)} {de(nh * 100, 0)} %</span><span>kein Tor {de(r["p0"] * 100, 0)} %</span>'
           f'<span style="color:var(--a)">{de(na * 100, 0)} % {H(away)}</span></div>')
    details = "" if compact else threat_chart(r, with_l5) + pressure_html(r) + chances_defense_html(r)
    more = (details if with_l5 or compact else
            f'<details class="oc-more"><summary>Grafik & Details ▾</summary>{details}</details>')
    return (f'<div class="wr-card oc">{head}{tiles}{hz}{bar}<div class="wr-small" style="margin-top:4px">{H(stats)}</div>{more}</div>')

OV_MAX_STATS = 30   # so viele Spiele bekommen Statistik (1 Abfrage pro Spiel und Aktualisierung)


def overview_body():
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    alle = st.session_state.get("ov_alle", True)
    fx = [f for f in fx if f["fixture"]["status"].get("short") not in ("P",)]
    sel = fx if alle else [f for f in fx if f["league"].get("id") in TOP_LIGEN]
    # Top-Ligen zuerst, dann Spiele im Wettfenster, dann der Rest – alle Minuten
    sel = sorted(sel, key=lambda f: (f["league"].get("id") not in TOP_LIGEN,
                                     not (MIN_FROM <= (f["fixture"]["status"].get("elapsed") or 0) <= MIN_TO),
                                     f["fixture"]["status"].get("elapsed") or 0))
    rest = sel[OV_MAX_STATS:]
    sel = sel[:OV_MAX_STATS]
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%H:%M")
    except Exception:
        now = ""
    if not sel:
        if fx:
            txt_t, txt_x = "Gerade kein Top-Liga-Spiel live", f"{len(fx)} Spiele laufen weltweit – „Alle Ligen“ einschalten, um sie zu sehen."
        else:
            txt_t, txt_x = "Gerade läuft kein Spiel", "Die Übersicht prüft automatisch alle 2 Minuten. Die nächsten Anstoßzeiten stehen unten."
        try:
            day = [f for f in fixtures_by_date(berlin_today(0)) if f["fixture"]["status"].get("short") in ("NS", "TBD")]
        except Exception:
            day = []
        top = [f for f in day if f["league"]["id"] in TOP_LIGEN]
        nxt = sorted(top or day, key=lambda f: (f["fixture"]["date"], f["league"]["id"] not in TOP_LIGEN))[:12]
        st.markdown(f'<div class="es"><div class="i">⚽</div><div class="t">{H(txt_t)}</div><div class="x">{H(txt_x)}</div></div>', unsafe_allow_html=True)
        if nxt:
            st.markdown('<div class="wr-h2">Nächste Anstöße heute</div><div class="wr-card" style="padding:6px 16px">' + "".join(
                f'<div class="ko"><span class="tm">{H(f["fixture"]["date"][11:16])}</span><div><b>{H(f["teams"]["home"]["name"])} – {H(f["teams"]["away"]["name"])}</b>'
                f'<div class="lg">{H(f["league"].get("country", ""))} · {H(f["league"]["name"])}</div></div></div>' for f in nxt)
                + '</div><p class="wr-small">Vorab-Analyse mit Quoten: Reiter „📅 Vor dem Spiel“.</p>', unsafe_allow_html=True)
        return
    rows = []
    for f in sel:
        try:
            rows.append(scan_one(f))
        except Exception:
            pass
    prog_log(rows)
    win = [r for r in rows if r["has_stats"] and MIN_FROM <= r["minute"] <= MIN_TO]
    flt = st.session_state.get("ov_filter", "Alle Spiele")
    n_all = len(rows)
    if flt.startswith("🎯"):
        thr = st.session_state.get("ov_min", 45) / 100
        rows = [r for r in rows if r["has_stats"] and r["best"] >= thr and r["dom"] >= 0.6]
        rows.sort(key=lambda r: -r["best"])
    elif flt.startswith("🔥"):
        rows = [r for r in rows if r["has_stats"] and r["p1"] >= 0.65]
        rows.sort(key=lambda r: -r["p1"])
    elif flt.startswith("🧊"):
        rows = [r for r in rows if r["has_stats"] and r["p1"] < 0.4]
        rows.sort(key=lambda r: r["p1"])
    elif flt.startswith("⭐"):
        fol = set(store_get()["follow"])
        extra = [x for x in rest if x["fixture"]["id"] in fol]
        for x in extra:
            try:
                rows.append(scan_one(x))
            except Exception:
                pass
        rows = [r for r in rows if r["fid"] in fol]
    st.markdown(f'<p class="wr-small">Stand {H(now)} Uhr · {len(rows) + len(rest)} Spiele live · {len(win)} im Wettfenster (Minute 55–80) · '
                f'API übrig: {H(st.session_state.get("af_left", "?"))}</p>', unsafe_allow_html=True)
    fol = set(store_get()["follow"])
    if flt == "Alle Spiele":
        rows.sort(key=lambda r: (r["fid"] not in fol, not (MIN_FROM <= r["minute"] <= MIN_TO), not r["has_stats"], -r["minute"]))
    else:
        st.markdown(f'<p class="wr-small"><b>Filter:</b> {len(rows)} von {n_all} Spielen passen' + (" – stärkstes zuerst" if rows else "") + '</p>', unsafe_allow_html=True)
        if not rows:
            st.markdown('<div class="wr-status bad">Gerade passt kein Spiel zum Filter. Die Übersicht prüft automatisch weiter.</div>', unsafe_allow_html=True)
    for r in rows:
        st.markdown(ov_card(r).replace('<div class="wr-card oc">', '<div class="wr-card oc" style="border:2px solid #E0A800">', 1) if r["fid"] in fol else ov_card(r),
                    unsafe_allow_html=True)
        c1, c2 = st.columns([1, 3])
        with c1:
            star_button(r["fid"], f"ov_star_{r['fid']}")
        with c2:
            if st.button("📊 Spiel öffnen ›", key=f"ov_open_{r['fid']}", use_container_width=True):
                st.session_state["detail_fid"] = r["fid"]
                st.rerun()
    if rest:
        st.markdown(f'<div class="wr-h2">Weitere {len(rest)} Live-Spiele</div><div class="wr-card">' + "".join(
            f'<p style="margin:4px 0"><b>{x["fixture"]["status"].get("elapsed") or 0}\'</b> {H(x["teams"]["home"]["name"])} '
            f'{x["goals"]["home"]}:{x["goals"]["away"]} {H(x["teams"]["away"]["name"])} <span class="wr-small">· {H(x["league"].get("country", ""))} {H(x["league"]["name"])}</span></p>'
            for x in rest) + '<p class="wr-small">Ohne Statistik, um Abfragen zu sparen. Volle Karten gibt es für die ersten 30 Spiele.</p></div>',
            unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Für Quoten und Form: Spiel öffnen. Statistik ist keine Garantie. Wetten ab 18.</p>', unsafe_allow_html=True)


def overview_tab(bank):
    c1, c2 = st.columns(2)
    with c1:
        st.toggle("Alle Ligen", value=True, key="ov_alle")
    with c2:
        auto = st.toggle("Auto alle 2 Min.", value=True, key="ov_auto")
    st.selectbox("Filter", ["Alle Spiele", "⭐ Nur verfolgte Spiele", "🎯 Wer schießt eher das nächste Tor? (klarer Favorit)", "🔥 Tor fällt wahrscheinlich", "🧊 Eher kein Tor mehr"],
                 key="ov_filter")
    if st.session_state.get("ov_filter", "").startswith("🎯"):
        st.slider("Mindest-Chance aufs nächste Tor für ein Team", 35, 70, 45, step=5, format="%d %%", key="ov_min")
    frag = getattr(st, "fragment", None)
    if auto and frag:
        frag(run_every=120)(overview_body)()
    else:
        overview_body()


# ---------------- 🏦 Buchmacher-Blick: denkt wie der Buchmacher, sucht seine Schwachstellen ----------------
@st.cache_resource
def odds_store():
    return {}


def track_odds(fid, minute, tips):
    """Merkt sich jede Quote -> (erste Quote, Minute) und liefert Veränderung in %."""
    store = odds_store()
    for t in tips:
        key = (fid, t["markt"], t["auswahl"])
        hist = store.setdefault(key, [])
        if not hist or hist[-1][0] != minute:
            hist.append((minute, t["q"]))
            del hist[:-30]
        first = next((h for h in hist if minute - h[0] <= 15), hist[0])
        t["q_first"], t["q_first_min"] = first[1], first[0]
        t["q_move"] = (t["q"] / first[1] - 1) * 100 if first[1] else 0.0


def last_event(f, kinds=("Goal", "Card")):
    """Letztes Tor / letzte Rote Karte aus den Live-Daten (falls die API sie mitliefert)."""
    ev = [e for e in (f.get("events") or []) if e.get("type") in kinds and (e.get("type") != "Card" or "red" in norm(e.get("detail", "")))]
    if not ev:
        return None
    e = max(ev, key=lambda e: ((e.get("time") or {}).get("elapsed") or 0) + ((e.get("time") or {}).get("extra") or 0) / 100)
    return {"type": e.get("type"), "min": (e.get("time") or {}).get("elapsed") or 0, "team": (e.get("team") or {}).get("name", "")}


def bm_judge(t, minute, m, ev):
    """Buchmacher-Sicht: wo liegt der Buchmacher daneben, wo weiß er vermutlich mehr?"""
    pros, cons = [], []
    edge = (t["p_model"] - t["p_market"]) * 100
    v = t["value"]
    if edge >= 4:
        pros.append(f"Buchmacher sieht {de(t['p_market'] * 100, 0)} %, Statistik {de(t['p_model'] * 100, 0)} % → er unterschätzt das um {de(edge, 0)} Punkte")
    elif edge <= -10:
        cons.append(f"Buchmacher sieht {de(t['p_market'] * 100, 0)} %, Statistik nur {de(t['p_model'] * 100, 0)} % – er weiß hier evtl. mehr")
    mv = t.get("q_move", 0.0)
    if t.get("q_first") and abs(mv) >= 3:
        if mv <= -8 and edge < 8:
            cons.append(f"Quote fällt stark ({de(t['q_first'])} → {de(t['q'])}) – vermutlich Profi-Geld, nicht dagegen wetten")
        elif mv <= -3:
            pros.append(f"Quote fällt ({de(t['q_first'])} → {de(t['q'])}) – der Markt geht in deine Richtung, früh sein lohnt")
        elif mv >= 5 and edge >= 0:
            pros.append(f"Quote steigt ({de(t['q_first'])} → {de(t['q'])}), obwohl die Statistik dafür spricht – Buchmacher hinkt hinterher")
    if ev and 0 <= minute - ev["min"] <= 10:
        if ev["type"] == "Goal":
            pros.append(f"Tor vor {minute - ev['min']} Min. ({ev['team']}) – Buchmacher überreagieren oft direkt nach Toren") if edge > 0 else \
                cons.append(f"Tor vor {minute - ev['min']} Min. – Markt noch unruhig, Quote kann springen")
        else:
            cons.append(f"Rote Karte vor {minute - ev['min']} Min. ({ev['team']}) – Lage unklar, Modell kennt Platzverweise nur grob")
    if m.get("mo"):
        pros.append("Druck der letzten Minuten ist eingerechnet – das bilden Live-Quoten oft zu langsam ab") if edge > 0 else None
    if t["margin"] is not None and t["margin"] > MARGE_MAX:
        cons.append(f"Marge {de(t['margin'], 1)} % – Buchmacher kassiert hier zu viel")
    if v is not None and v > 25:
        cons.append(f"Value {de(v, 0)} % ist zu schön – Quote wohl veraltet oder Markt gleich gesperrt")
    if t["q"] >= 3 and edge > 0:
        cons.append("Außenseiter-Quote: Buchmacher setzen die meist zu niedrig – nur kleiner Vorteil real")
    return edge, pros, cons


def bm_card(t, k, bank):
    lvl = t["bm_lvl"]
    num_html = f'<span class="wr-no">{k}</span>' if k else ""
    mv = t.get("q_move", 0.0)
    trend = "–" if not t.get("q_first") or abs(mv) < 1 else (f"▼ {de(mv, 0)} %" if mv < 0 else f"▲ +{de(mv, 0)} %")
    stake_txt = de(bank_stake(lvl, bank)) + " €" if lvl != "no" else "–"
    li = "".join(f'<li class="g">{H(x)}</li>' for x in t["bm_pros"]) + "".join(f'<li class="{"r" if lvl == "no" else "y"}">{H(x)}</li>' for x in t["bm_cons"]) \
        + "".join(f'<li class="y">{H(x)}</li>' for x in t["why_bad"][:2] if not x.startswith("Statistik "))
    return (f'<div class="wr-tip {lvl}"><h4>{num_html}<span class="wr-amp {lvl}">{AMP[lvl]}</span>{H(t["game"])} · {H(t["markt"])}: <b>{H(t["auswahl"])}</b></h4>'
            f'<div class="wr-q">{de(t["q"])}<small>Live-Quote</small></div>'
            '<div class="wr-chips">'
            f'<div><span>Buchmacher</span><b>{de(t["p_market"] * 100, 0)} %</b></div>'
            f'<div><span>Statistik</span><b>{de(t["p_model"] * 100, 0)} %</b></div>'
            f'<div><span>Value</span><b class="{"g" if (t["value"] or 0) >= VALUE_MIN else ""}">{"+" if (t["value"] or 0) >= 0 else ""}{de(t["value"], 1)} %</b></div>'
            f'<div><span>Quote-Trend</span><b>{H(trend)}</b></div>'
            f'<div><span>Mindestquote</span><b>{de(1.05 / t["p_model"]) if t["p_model"] else "–"}</b></div>'
            f'<div><span>Einsatz</span><b>{stake_txt}</b></div></div>'
            f'<ul>{li}</ul></div>')


def bm_scan_game(f):
    fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
    gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    S = stat_map(fixture_stats(fid), f["teams"]["home"]["id"])
    if not (S["home"] or S["away"]):
        return None
    m = model(minute, gh, ga, S, fid)
    short = f["fixture"]["status"].get("short")
    mh = model_ht(minute, gh, ga, m) if (short == "1H" or (short in (None, "LIVE") and minute <= 45)) else None
    od = live_odds(fid)
    tips = [t for t in analyse(od, m, minute, None, mh) if t["value"] is not None and t["p_model"] is not None] if od else []
    track_odds(fid, minute, tips)
    ev = last_event(f)
    game = f"{minute}' {home} {gh}:{ga} {away}"
    for t in tips:
        edge, pros, cons = bm_judge(t, minute, m, ev)
        t["game"], t["edge"], t["bm_pros"], t["bm_cons"] = game, edge, pros, cons
        hard = [x for x in cons if "Profi-Geld" in x or "weiß hier evtl. mehr" in x or "zu schön" in x or "kassiert" in x]
        if hard or t["lvl"] == "no" or (t["value"] or 0) < 2 or edge < 2:
            t["bm_lvl"] = "no"
        elif t["lvl"] == "go" and (t["value"] or 0) >= VALUE_MIN and edge >= 4 and not cons:
            t["bm_lvl"] = "go"
        else:
            t["bm_lvl"] = "small"
        t["bm_score"] = (t["value"] or 0) + edge * 0.5 + len(pros) * 2 - len(cons) * 4
    # Zusammenfassung: wie sieht der Buchmacher das Spiel vs. Statistik?
    over = next((t for t in tips if t["markt"] == "Über/Unter" and t["auswahl"].startswith(f"Über {de(gh + ga + 0.5, 1)}")), None)
    return {"f": f, "m": m, "tips": tips, "ev": ev, "has_odds": bool(od), "over": over, "game": game, "home": home, "away": away}


def bm_tab(bank):
    with st.expander("ℹ️ Wie denkt der Buchmacher?"):
        st.markdown('<div class="wr-card"><b>So denkt der Buchmacher:</b> faire Chance schätzen → Marge drauf → dem Markt folgen. '
                    '<b>Seine Schwächen:</b> Überreaktion nach Toren, stille Dominanz bei 0:0 zu spät erkannt, Quoten hinken dem Druck der letzten Minuten hinterher. '
                    '<p class="wr-small" style="margin:6px 0 0">Dieser Reiter vergleicht seine Chance (aus der Quote, Marge raus) mit deiner Statistik, verfolgt die Quotenbewegung '
                    'und zeigt nur Wetten, wo er vermutlich falsch liegt. Fällt eine Quote stark, warnt er: dann weiß der Markt meist mehr.</p></div>', unsafe_allow_html=True)
    c1, c2 = st.columns(2)
    with c1:
        st.toggle("Alle Ligen (mehr Abfragen)", value=False, key="bm_alle")
    with c2:
        auto = st.toggle("Auto alle 3 Min.", value=True, key="bm_auto")
    st.radio("Zeitfenster", ["Minute 55–80 (deine Regel)", "Minute 20–41 (1. HZ)", "Alle Minuten"], key="bm_fenster", horizontal=False)
    frag = getattr(st, "fragment", None)
    if auto and frag:
        frag(run_every=180)(bm_body)(bank, True)
    else:
        bm_body(bank, st.button("🏦 Jetzt prüfen", type="primary", use_container_width=True, key="bm_btn"))


def bm_scan_all(cand):
    games, err = [], 0
    for f in cand:
        try:
            g = bm_scan_game(f)
            if g:
                games.append(g)
        except Exception:
            err += 1
    try:
        from zoneinfo import ZoneInfo
        ts = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%H:%M")
    except Exception:
        ts = ""
    st.session_state["bm_res"] = {"games": games, "err": err, "time": ts}


def bm_body(bank, run):
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    alle = st.session_state.get("bm_alle", False)
    fenster = st.session_state.get("bm_fenster", "Minute 55–80")
    lo, hi = (MIN_FROM, MIN_TO) if fenster.startswith("Minute 55") else (20, 41) if fenster.startswith("Minute 20") else (0, 130)
    cand = [f for f in fx if (alle or f["league"].get("id") in TOP_LIGEN) and lo <= int(f["fixture"]["status"].get("elapsed") or 0) <= hi
            and f["fixture"]["status"].get("short") not in ("HT", "BT", "P")][:15]
    if not cand:
        st.markdown(f'<div class="wr-card"><b>Gerade kein passendes Live-Spiel</b> ({len(fx)} Spiele weltweit live). '
                    '<p class="wr-small">Anderes Zeitfenster oder „Alle Ligen“ wählen. Die Seite prüft automatisch weiter.</p></div>', unsafe_allow_html=True)
        return
    if run:
        with st.spinner(f"Denke wie ein Buchmacher … ({len(cand)} Spiele)"):
            bm_scan_all(cand)
    st.markdown(f'<p class="wr-small"><b>{len(cand)} Spiele</b> geprüft · ca. {2 * len(cand)} Abfragen pro Durchlauf · übrig: {H(st.session_state.get("af_left", "?"))} · '
                'ab dem 2. Durchlauf sieht die App auch die Quotenbewegung.</p>', unsafe_allow_html=True)
    res = st.session_state.get("bm_res")
    if not res:
        return
    games = res["games"]
    allt = [t for g in games for t in g["tips"]]
    best = {}
    for t in sorted([t for t in allt if t["bm_lvl"] != "no"], key=lambda t: ({"go": 0, "small": 1}[t["bm_lvl"]], -t["bm_score"])):
        if len(best.setdefault(t["game"], [])) < 2:
            best[t["game"]].append(t)
    top = sorted([t for ts in best.values() for t in ts], key=lambda t: ({"go": 0, "small": 1}[t["bm_lvl"]], -t["bm_score"]))
    warn = [t for t in allt if any("Profi-Geld" in x or "weiß hier evtl. mehr" in x for x in t["bm_cons"])]
    st.markdown(f'<div class="wr-h2">🏦 Vorteile gegen den Buchmacher: {sum(1 for t in top if t["bm_lvl"] == "go")} grün · {sum(1 for t in top if t["bm_lvl"] == "small")} gelb</div>'
                f'<p class="wr-small">Prüfung von {H(res["time"])} Uhr · {len(games)} Spiele mit Statistik · {sum(1 for g in games if g["has_odds"])} mit Live-Quoten'
                + (f' · {res["err"]} Fehler' if res["err"] else "") + '</p>'
                + ("".join(bm_card(t, k, bank) for k, t in enumerate(top[:10], 1)) if top else
                   '<div class="wr-status bad">Gerade liegt der Buchmacher überall ungefähr richtig. Kein Vorteil = nicht wetten. In ein paar Minuten noch mal prüfen.</div>'),
                unsafe_allow_html=True)
    # Spiel für Spiel: Buchmacher-Sicht vs. Statistik
    rows = ""
    for g in games:
        m = g["m"]
        p1 = 1 - m["p0"]
        o = g["over"]
        if o:
            diff = (p1 - o["p_market"]) * 100
            txt = ("unterschätzt Tore" if diff >= 5 else "überschätzt Tore" if diff <= -5 else "liegt bei Toren ungefähr richtig")
            line = f'Noch ein Tor: Buchmacher {de(o["p_market"] * 100, 0)} % · Statistik {de(p1 * 100, 0)} % → Buchmacher <b>{txt}</b>'
        else:
            line = f'Noch ein Tor laut Statistik: {de(p1 * 100, 0)} % (keine passende Quote)'
        ev = g["ev"]
        evt = f' · letztes {"Tor" if ev["type"] == "Goal" else "Rot"}: Min. {ev["min"]}' if ev else ""
        rows += f'<p style="margin:8px 0"><b>{H(g["game"])}</b>{H(evt)}<br><span class="wr-small">{line}</span></p>'
    if rows:
        with st.expander(f"Spiel für Spiel: Buchmacher vs. Statistik ({len(games)})"):
            st.markdown(rows, unsafe_allow_html=True)
    if warn:
        with st.expander(f"⚠️ {len(warn)}× hier weiß der Markt vermutlich mehr – Finger weg"):
            st.markdown("".join(bm_card(dict(t, bm_lvl="no"), 0, bank) for t in warn[:10]), unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Wichtig: Gewinnst du dauerhaft, begrenzen Buchmacher oft deine Einsätze – Konten bei 2–3 Anbietern helfen. '
                'Quote vor dem Setzen in deiner App prüfen. Wetten ab 18.</p>', unsafe_allow_html=True)


# ---------------- Letzte 5 Spiele & Direktvergleich ----------------
@st.cache_data(ttl=21600, show_spinner=False)
def team_last(team_id, n=5):
    r = af_get("/fixtures", team=team_id, last=n, timezone="Europe/Berlin")
    return sorted(r, key=lambda f: f["fixture"]["date"], reverse=True)


@st.cache_data(ttl=21600, show_spinner=False)
def head2head(a, b, n=5):
    r = af_get("/fixtures/headtohead", h2h=f"{a}-{b}", last=n, timezone="Europe/Berlin")
    return sorted(r, key=lambda f: f["fixture"]["date"], reverse=True)


def team_form_html(team_id, name, cls, games):
    if not games:
        return f'<p><b style="color:var({cls})">{H(name)}</b>: keine Daten</p>'
    rows, res, gf_all, ga_all, o25, btts, cs = "", "", 0, 0, 0, 0, 0
    for g in games:
        home = g["teams"]["home"]["id"] == team_id
        gf, ga = (g["goals"]["home"], g["goals"]["away"]) if home else (g["goals"]["away"], g["goals"]["home"])
        gf, ga = gf or 0, ga or 0
        opp = g["teams"]["away"]["name"] if home else g["teams"]["home"]["name"]
        r = "S" if gf > ga else "U" if gf == ga else "N"
        col = {"S": "var(--good)", "U": "var(--mid)", "N": "var(--bad)"}[r]
        ht = (g.get("score") or {}).get("halftime") or {}
        hts = f' <span class="wr-small">(HZ {ht.get("home")}:{ht.get("away")})</span>' if ht.get("home") is not None else ""
        rows += (f'<div style="display:flex;gap:8px;align-items:center;margin:3px 0"><span class="wr-fm" style="background:{col}">{r}</span>'
                 f'<span class="wr-small" style="min-width:42px">{H(g["fixture"]["date"][8:10])}.{H(g["fixture"]["date"][5:7])}.</span>'
                 f'<span>{"🏠" if home else "✈️"} {H(opp)} <b>{gf}:{ga}</b>{hts}</span></div>')
        res += r
        gf_all, ga_all = gf_all + gf, ga_all + ga
        o25 += (gf + ga) > 2
        btts += gf > 0 and ga > 0
        cs += ga == 0
    n = len(games)
    pts = res.count("S") * 3 + res.count("U")
    return (f'<div style="margin:8px 0 12px"><b style="color:var({cls})">{H(name)}</b> '
            f'<span class="wr-small">{res.count("S")} S · {res.count("U")} U · {res.count("N")} N · {pts} Punkte</span>{rows}'
            f'<div class="wr-small">Tore {gf_all}:{ga_all} (Ø {de(gf_all / n, 1)} : {de(ga_all / n, 1)}) · Über 2,5 in {o25}/{n} · '
            f'beide trafen {btts}/{n} · zu Null {cs}/{n}</div></div>')


def history_block(f):
    hid, aid = f["teams"]["home"]["id"], f["teams"]["away"]["id"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    with st.spinner("Hole die letzten Spiele …"):
        try:
            lh = [g for g in team_last(hid) if g["fixture"]["id"] != f["fixture"]["id"]][:5]
            la = [g for g in team_last(aid) if g["fixture"]["id"] != f["fixture"]["id"]][:5]
        except Exception as e:
            st.error(f"Fehler beim Laden: {e}")
            return
        try:
            hh = [g for g in head2head(hid, aid) if g["fixture"]["id"] != f["fixture"]["id"]][:5]
        except Exception:
            hh = []
    h2h = ""
    if hh:
        li = ""
        tore = []
        for g in hh:
            gh_, ga_ = g["goals"]["home"] or 0, g["goals"]["away"] or 0
            tore.append(gh_ + ga_)
            li += (f'<div style="margin:3px 0"><span class="wr-small">{H(g["fixture"]["date"][:4])}</span> '
                   f'{H(g["teams"]["home"]["name"])} <b>{gh_}:{ga_}</b> {H(g["teams"]["away"]["name"])}</div>')
        wins_h = sum(1 for g in hh if (g["goals"]["home"] or 0) != (g["goals"]["away"] or 0) and
                     ((g["teams"]["home"]["id"] == hid) == ((g["goals"]["home"] or 0) > (g["goals"]["away"] or 0))))
        draws = sum(1 for g in hh if (g["goals"]["home"] or 0) == (g["goals"]["away"] or 0))
        h2h = (f'<div class="wr-h2" style="font-size:1.1rem;margin-top:6px">Direktvergleich</div>{li}'
               f'<div class="wr-small">{H(home)} {wins_h} Siege · {draws} Remis · {H(away)} {len(hh) - wins_h - draws} Siege · '
               f'Ø {de(sum(tore) / len(tore), 1)} Tore · Über 2,5 in {sum(1 for t in tore if t > 2)}/{len(tore)}</div>')
    st.markdown('<div class="wr-card" style="margin-top:-6px">'
                + team_form_html(hid, home, "--h", lh) + team_form_html(aid, away, "--a", la) + h2h
                + '<p class="wr-small" style="margin:8px 0 0">S = Sieg · U = Unentschieden · N = Niederlage · 🏠 Heim · ✈️ Auswärts. Kostet einmalig 3 Abfragen, dann 6 Std. gespeichert.</p></div>',
                unsafe_allow_html=True)


# ---------------- 📈 Quotenverlauf (vom Rekorder auf GitHub, Zweig "data") ----------------
@st.cache_data(ttl=120, show_spinner=False)
def load_odds_history(fid):
    url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/data/odds/{fid}.json"
    try:
        r = requests.get(url, timeout=15)
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except ValueError:
        return None


QLAB = {"1": "1 (Heim)", "X": "X", "2": "2 (Auswärts)", "O2.5": "Über 2,5", "U2.5": "Unter 2,5",
        "NG1": "Nächstes Tor Heim", "NG0": "Kein Tor mehr", "NG2": "Nächstes Tor Auswärts"}
NG_RX = r"next goal|which team will score|team to score next|team to score first|first team to score"


def odds_history_block(f):
    data = load_odds_history(f["fixture"]["id"])
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    if not data or not data.get("points"):
        st.markdown('<p class="wr-small">📈 Ganzer Verlauf als Diagramm: erscheint hier, sobald der Quoten-Rekorder auf GitHub läuft.</p>', unsafe_allow_html=True)
        return
    pts = data["points"]
    pre = [p for p in pts if p["phase"] == "pre"]
    live = [p for p in pts if p["phase"] == "live"]
    markt = st.radio("Markt", ["1 / X / 2", "Über/Unter 2,5", "Nächstes Tor"], horizontal=True, key=f"ovq_m_{f['fixture']['id']}")
    keys = ["1", "X", "2"] if markt.startswith("1") else ["O2.5", "U2.5"] if markt.startswith("Über") else ["NG1", "NG0", "NG2"]
    try:
        import pandas as pd
        rows = []
        for p in pts:
            row = {"Zeit": pd.to_datetime(p["t"])}
            for k in keys:
                if p["q"].get(k) is not None:
                    row[QLAB[k]] = p["q"][k]
            rows.append(row)
        df = pd.DataFrame(rows).set_index("Zeit").sort_index()
        if len(df) >= 2:
            st.line_chart(df, height=220)
    except Exception:
        pass
    first = pre[0] if pre else pts[0]
    kick = pre[-1] if pre else None
    last = pts[-1]
    lines, hints = "", []
    for k in keys:
        a, b, c = first["q"].get(k), (kick or {}).get("q", {}).get(k), last["q"].get(k)
        if a is None or c is None:
            continue
        ch_pre = (b / a - 1) * 100 if (a and b) else None
        lines += (f'<tr><td><b>{H(QLAB[k])}</b></td><td>{de(a)}</td><td>{de(b) if b else "–"}</td><td>{de(c)}</td>'
                  f'<td>{(("▼ " if ch_pre < 0 else "▲ +") + de(ch_pre, 0) + " %") if ch_pre is not None and abs(ch_pre) >= 1 else "–"}</td></tr>')
        who = {"1": home, "2": away, "X": "Unentschieden", "O2.5": "Über 2,5", "U2.5": "Unter 2,5",
               "NG1": f"Nächstes Tor {home}", "NG0": "Kein Tor mehr", "NG2": f"Nächstes Tor {away}"}[k]
        if ch_pre is not None and ch_pre <= -7:
            hints.append(f"🔻 {who}: vor dem Spiel von {de(a)} auf {de(b)} gefallen – da liegt vermutlich Profi-Geld drauf. Nicht dagegen wetten.")
        elif ch_pre is not None and ch_pre >= 7:
            hints.append(f"🔺 {who}: vor dem Spiel von {de(a)} auf {de(b)} gestiegen – der Markt glaubt weniger daran.")
    if live:
        l0 = live[0]
        hints.append(f"Live seit Minute {l0.get('min') or '?'} aufgezeichnet · letzter Stand {H(str(last.get('score') or ''))} in Minute {last.get('min') or '?'}")
    src = (pre[-1]["src"] if pre else "Live")
    st.markdown('<div class="wr-card" style="margin-top:-6px">'
                '<table style="width:100%;border-collapse:collapse;font-size:.95rem"><tr class="wr-small"><td>Wette</td><td>Eröffnung</td><td>Anpfiff</td><td>Jetzt</td><td>vor Anpfiff</td></tr>'
                + lines + '</table>'
                + "".join(f'<p style="margin:6px 0">{H(h)}</p>' for h in hints)
                + f'<p class="wr-small" style="margin:6px 0 0">Vorab-Quelle: {H(src)} · {len(pre)} Vorab- und {len(live)} Live-Punkte · '
                  'Eröffnung = erste gespeicherte Quote.</p></div>', unsafe_allow_html=True)


# ---------------- Vorab-Quote (letzter Stand vor Anpfiff) vs. Live-Quote ----------------
def pick_pre(books):
    """Pinnacle, sonst Median aller Buchmacher: 1/X/2 und Über/Unter 2,5."""
    import statistics
    per, pin = {}, {}
    for bk in books or []:
        is_pin = "pinnacle" in norm(bk.get("name", ""))
        for bet in bk.get("bets", []):
            name = norm(bet.get("name", ""))
            for v in bet.get("values", []):
                val, q = norm(v.get("value", "")), fnum(v.get("odd"))
                if not q:
                    continue
                key = None
                if name == "match winner":
                    key = {"home": "1", "draw": "X", "away": "2"}.get(val)
                elif name == "goals over/under":
                    key = {"over 2.5": "O2.5", "under 2.5": "U2.5"}.get(val)
                elif re.search(NG_RX, name) and "half" not in name:
                    key = {"home": "NG1", "away": "NG2", "draw": "NG0", "no goal": "NG0", "none": "NG0"}.get(val)
                if key:
                    per.setdefault(key, []).append(q)
                    if is_pin:
                        pin[key] = q
    if len([k for k in pin if k in ("1", "X", "2")]) >= 3:
        rest = {k: statistics.median(v) for k, v in per.items() if k not in pin}
        return {**rest, **pin}, "Pinnacle"
    if not per:
        return {}, ""
    return {k: statistics.median(v) for k, v in per.items()}, f"Schnitt von {max(len(v) for v in per.values())} Buchmachern"


def pick_live_main(od, goals_now=0):
    out = {}
    if not od:
        return out
    ng = {}
    for bet in od[0].get("odds", []):
        name = norm(bet.get("name", ""))
        for v in bet.get("values", []):
            if v.get("suspended"):
                continue
            val, q = norm(v.get("value", "")), fnum(v.get("odd"))
            if not q:
                continue
            if re.search(r"^(fulltime result|match winner|1x2)$", name):
                k = {"home": "1", "draw": "X", "away": "2"}.get(val)
                if k:
                    out[k] = q
            elif re.search(r"^(over/under line|over/under|match goals)$", name) and fnum(v.get("handicap")) == 2.5 and val in ("over", "under"):
                out["O2.5" if val == "over" else "U2.5"] = q
            elif re.search(NG_RX, name) and "half" not in name:
                k = {"home": "NG1", "1": "NG1", "away": "NG2", "2": "NG2", "no goal": "NG0", "none": "NG0", "neither": "NG0"}.get(val)
                if k:
                    ng.setdefault((name, fnum(v.get("handicap"))), {})[k] = q
    if ng:
        def ok(g):
            if "NG1" not in g or "NG2" not in g:
                return False
            s_ = sum(1 / x for x in g.values())
            return 0.98 < s_ < 1.25
        cands = [(key, g) for key, g in ng.items() if ok(g)]
        pref = [c for c in cands if c[0][1] == goals_now + 1] or cands
        three = [c for c in pref if "NG0" in c[1]]
        best = (three or pref or [None])[0]
        if best:
            out.update(best[1])
            if "NG0" not in best[1]:
                out["NG_2WAY"] = True
    return out


@st.cache_resource
def odds_range_store():
    return {}


def pre_ranges(books):
    """Niedrigste/höchste Vorab-Quote über alle Buchmacher."""
    rng = {}
    for bk in books or []:
        for bet in bk.get("bets", []):
            name = norm(bet.get("name", ""))
            for v in bet.get("values", []):
                val, q = norm(v.get("value", "")), fnum(v.get("odd"))
                if not q:
                    continue
                key = None
                if name == "match winner":
                    key = {"home": "1", "draw": "X", "away": "2"}.get(val)
                elif name == "goals over/under":
                    key = {"over 2.5": "O2.5", "under 2.5": "U2.5"}.get(val)
                elif re.search(NG_RX, name) and "half" not in name:
                    key = {"home": "NG1", "away": "NG2", "draw": "NG0", "no goal": "NG0", "none": "NG0"}.get(val)
                if key:
                    lo, hi = rng.get(key, (q, q))
                    rng[key] = (min(lo, q), max(hi, q))
    return rng


def update_range(fid, key, q, minute=None):
    """Merkt sich die niedrigste und höchste Quote (mit Minute), solange die App das Spiel abfragt."""
    if not q:
        return
    st_ = odds_range_store().setdefault(fid, {})
    lo, hi = st_.get(key, ((q, minute), (q, minute)))
    if q < lo[0]:
        lo = (q, minute)
    if q > hi[0]:
        hi = (q, minute)
    st_[key] = (lo, hi)


def fit_summary(fits, who, minute, win=None):
    """Kurzes Urteil: wo passen Statistik und Quote zusammen – und wo ist sogar Value?"""
    if not fits:
        return ""
    lo_w, hi_w = win or (MIN_FROM, MIN_TO)
    in_window = lo_w <= minute <= hi_w
    best = [f for f in fits if GAP_MIN <= f[1] <= GAP_MAX and Q_MIN <= f[3] <= Q_MAX and (f[4] or 0) >= VALUE_MIN]
    agree = [f for f in fits if abs(f[1]) <= 5 and f[2] >= 0.55 and Q_MIN <= f[3] <= Q_MAX]
    clash = [f for f in fits if f[1] <= -10]
    out = []
    for k, d, p, q, v in sorted(best, key=lambda x: -(x[4] or 0))[:2]:
        out.append(f'🟢 <b>{H(who[k])} @ {de(q)}</b>: Statistik {de(p * 100, 0)} % sieht mehr als der Markt (+{de(d, 0)} Punkte) – Value +{de(v, 0)} %, Quote in deinem Bereich'
                   + ("" if in_window else f" · aber Minute {minute} ist außerhalb {lo_w}–{hi_w}"))
    for k, d, p, q, v in sorted(agree, key=lambda x: -x[2])[:2]:
        out.append(f'✅ <b>{H(who[k])} @ {de(q)}</b>: Statistik und Quote passen ({de(p * 100, 0)} %) – richtige Richtung, aber fair bewertet, kein Extra-Vorteil')
    for k, d, p, q, v in sorted(clash, key=lambda x: x[1])[:2]:
        out.append(f'⚠️ <b>{H(who[k])}</b>: Markt sieht {de(-d, 0)} Punkte mehr als die Statistik – der Buchmacher weiß evtl. mehr (Rote Karte, Verletzung)')
    if not out:
        out.append("Bei diesen Märkten (Sieg, Über/Unter 2,5, nächstes Tor) keine klare Übereinstimmung – lieber nicht wetten. "
                   "Andere Linien (z. B. Über/Unter 3,5/4,5) prüft der Tipp oben auf der Seite mit.")
    head = "Urteil: Statistik vs. Quote"
    return (f'<div style="margin-top:10px;padding:8px 10px;border-radius:10px;background:rgba(180,80,26,.07)"><b>{head}</b>'
            + "".join(f'<p style="margin:6px 0">{x}</p>' for x in out) + '</div>')


def pre_vs_live_block(r):
    f, m = r["f"], r["m"]
    fid = f["fixture"]["id"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    with st.spinner("Hole Vorab- und Live-Quoten …"):
        try:
            books_pre = prematch_odds(fid)
            pre, src = pick_pre(books_pre)
            pr_rng = pre_ranges(books_pre)
        except Exception:
            pre, src, pr_rng = {}, "", {}
        try:
            lv = pick_live_main(live_odds(fid), r["gh"] + r["ga"])
        except Exception:
            lv = {}
    if not pre and not lv:
        st.markdown('<div class="wr-status bad">Für dieses Spiel gibt es weder Vorab- noch Live-Quoten bei API-Football.</div>', unsafe_allow_html=True)
        return
    src_lab = "Statistik"
    if not r["has_stats"]:
        mp = model_from_pre(pre, r["minute"], r["gh"], r["ga"])
        if mp:
            m, src_lab = mp, "Vorab-Modell"
            st.markdown('<div class="wr-status warn">⚠️ <b>Keine Live-Statistik</b> für dieses Spiel. Die Prozente kommen aus den '
                        '<b>Quoten vor dem Spiel</b> (Teamstärke), hochgerechnet auf Restzeit und Spielstand. Was im Spiel passiert '
                        '(Druck, Chancen, Verletzungen), weiß dieses Modell nicht → <b>Value nur mit Vorsicht</b>, Ampel nie grün.</div>',
                        unsafe_allow_html=True)
        else:
            m, src_lab = None, None
            st.markdown('<div class="wr-status bad">Keine Live-Statistik und keine Vorab-Quoten → die App kann hier <b>keine eigene Chance</b> '
                        'berechnen. Nur die Quoten werden angezeigt, Value gibt es nicht.</div>', unsafe_allow_html=True)
    pm = ({"1": p_model(m, "Match Winner", "Home", None), "X": p_model(m, "Match Winner", "Draw", None), "2": p_model(m, "Match Winner", "Away", None),
           "O2.5": p_model(m, "Over/Under", "Over", "2.5"), "U2.5": p_model(m, "Over/Under", "Under", "2.5"),
           "NG1": p_model(m, "Next Goal", "Home", None), "NG0": p_model(m, "Next Goal", "No Goal", None), "NG2": p_model(m, "Next Goal", "Away", None)}
          if m else {})
    if m and lv.get("NG_2WAY") and (1 - m["p0"]) > 0.01:
        # Buchmacher-Markt ohne „kein Tor“ (Einsatz zurück, wenn kein Tor fällt) -> Chance, WENN ein Tor fällt
        pm["NG1"], pm["NG2"], pm["NG0"] = pm["NG1"] / (1 - m["p0"]), pm["NG2"] / (1 - m["p0"]), None
    who = {"1": home, "X": "Unentschieden", "2": away, "O2.5": "Über 2,5", "U2.5": "Unter 2,5",
           "NG1": f"Nächstes Tor {home}", "NG0": "Kein Tor mehr", "NG2": f"Nächstes Tor {away}"}
    labels = dict(QLAB, NG1=f"Nächstes Tor {home}", NG2=f"Nächstes Tor {away}")
    for k, (lo_, hi_) in pr_rng.items():
        if k.startswith("NG") and r["gh"] + r["ga"] > 0:
            continue
        update_range(fid, k, lo_, "vorab")
        update_range(fid, k, hi_, "vorab")
    for k, q_ in lv.items():
        if k != "NG_2WAY":
            update_range(fid, k, q_, r["minute"])
    rng = dict(odds_range_store().get(fid, {}))
    if r["gh"] + r["ga"] > 0:   # alte "erstes Tor"-Werte nicht mehr zeigen
        for k in ("NG1", "NG0", "NG2"):
            if k in rng and "vorab" in (rng[k][0][1], rng[k][1][1]):
                rng.pop(k)
    def mm_txt(k):
        if k not in rng:
            return ""
        (lo_, lm), (hi_, hm) = rng[k]
        tag = lambda m_: "" if m_ is None else (" vorab" if m_ == "vorab" else f" {m_}'")
        return (f'Tief <b style="color:var(--bad)">{de(lo_)}</b>{tag(lm)} · Hoch <b style="color:var(--good)">{de(hi_)}</b>{tag(hm)}')
    # Markt-Chance (Marge raus) je Gruppe
    pmk = {}
    for grp in (("1", "X", "2"), ("O2.5", "U2.5"), ("NG1", "NG0", "NG2")):
        qs = {k: lv[k] for k in grp if lv.get(k)}
        if len(qs) >= 2:
            s_ = sum(1 / q for q in qs.values())
            if 0.98 < s_ < 1.35:
                for k, q in qs.items():
                    pmk[k] = (1 / q) / s_
    def passt(k, p, b):
        if p is None or k not in pmk or p > 0.995 or p < 0.005:
            return "", None
        d = (p - pmk[k]) * 100
        if abs(d) <= 5:
            return f'<span style="color:var(--good)">✅ passt</span> (Markt {de(pmk[k] * 100, 0)} %)', d
        if d > GAP_WARN:
            return f'<span style="color:#B07800">⚠️ Statistik +{de(d, 0)} – verdächtig großer Abstand</span> (Markt {de(pmk[k] * 100, 0)} %)', d
        if d > 5:
            return f'<span style="color:var(--h)">📈 Statistik +{de(d, 0)}</span> (Markt {de(pmk[k] * 100, 0)} %)', d
        return f'<span style="color:var(--bad)">📉 Markt +{de(-d, 0)}</span> (Markt {de(pmk[k] * 100, 0)} %)', d
    rows, tips, fits = "", [], []
    for k in ("1", "X", "2", "O2.5", "U2.5", "NG1", "NG0", "NG2"):
        if k == "NG1" and any(x in pre or x in lv for x in ("NG1", "NG0", "NG2")):
            rows += '<div class="wr-small" style="padding:10px 0 2px;border-top:1px solid var(--line)"><b>Wer schießt das nächste Tor?</b>' + \
                    (' (Vorab = „erstes Tor“ – nur bei 0:0 direkt vergleichbar)' if r["gh"] + r["ga"] else ' (Vorab = „erstes Tor“)') + \
                    (' · Live-Markt ohne „kein Tor“: Statistik = Chance, <i>wenn</i> noch ein Tor fällt' if lv.get("NG_2WAY") else "") + '</div>'
        a, b, p = pre.get(k), lv.get(k), pm.get(k)
        if a is None and b is None:
            continue
        ch = (b / a - 1) * 100 if a and b else None
        val = (p * b - 1) * 100 if p is not None and b else None
        if p is not None and (p > 0.995 or p < 0.005):
            val = None
        out_plan = b is not None and not (Q_MIN <= b <= Q_MAX)
        col = ("var(--mut)" if out_plan or src_lab != "Statistik" else "var(--good)" if val is not None and val >= VALUE_MIN
               else "var(--bad)" if val is not None and val < 0 else "inherit")
        if k.startswith("NG") and r["gh"] + r["ga"] > 0:
            a = None   # "erstes Tor" vorab passt nicht mehr, wenn schon Tore gefallen sind
            ch = None
        ptxt, d = passt(k, p, b)
        if d is not None and b and p is not None:
            fits.append((k, d, p, b, val))
        ch_txt = (("▲ +" if ch > 0 else "▼ ") + de(ch, 0) + " %") if ch is not None and abs(ch) >= 1 else ""
        val_txt = (("+" if val >= 0 else "") + de(val, 0) + " %") if val is not None else "–"
        rows += ('<div style="padding:8px 0;border-top:1px solid var(--line)">'
                 f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">'
                 f'<b>{H(labels[k])}</b><span style="white-space:nowrap"><b style="font-size:1.15rem">{de(b) if b else "–"}</b>'
                 f'<span class="wr-small"> live</span> · Value <b style="color:{col}">{val_txt}</b></span></div>'
                 f'<div class="wr-small">Vorab {de(a) if a else "–"}' + (f' → {ch_txt}' if ch_txt else "") +
                 (f' · {mm_txt(k)}' if mm_txt(k) else "") + '</div>' +
                 (f'<div class="wr-small">{src_lab} <b>{de(p * 100, 0) + " %" if p is not None else "–"}</b>' + (f' · {ptxt}' if ptxt else "") if src_lab else '<div class="wr-small">keine eigene Chance') +
                 (' · <i>Quote außerhalb deines Plans</i>' if out_plan else "") + '</div></div>')
        if src_lab != "Statistik":
            continue
        if ch is not None and val is not None and ch >= 15 and val >= VALUE_MIN and Q_MIN <= b <= Q_MAX:
            tips.append(f"✅ {who[k]}: vor dem Spiel {de(a)}, jetzt {de(b)} (+{de(ch, 0)} %) – die Statistik sieht {de(p * 100, 0)} %, das ist Value von +{de(val, 0)} %.")
        elif ch is not None and ch >= 25 and (val is None or val < 0):
            tips.append(f"⚠️ {who[k]}: Quote stark gestiegen ({de(a)} → {de(b)}), aber die Live-Statistik gibt das nicht her – kein Value.")
    st.markdown(f'<div class="wr-card" style="margin-top:-6px"><b>Vor dem Spiel ({H(src) if src else "keine Vorab-Quote"}) vs. jetzt live</b>'
                + ('' if src == "Pinnacle" else '<div class="wr-small" style="color:var(--bad)">Pinnacle hat für dieses Spiel keine Vorab-Quote – ersatzweise Schnitt der anderen Buchmacher.</div>')
                + 
                '<div style="margin-top:6px">' + rows + '</div>'
                + (fit_summary(fits, who, r["minute"]) if src_lab == "Statistik" else "")
                + "".join(f'<p style="margin:6px 0">{H(t)}</p>' for t in tips)
                + f'<p class="wr-small" style="margin:6px 0 0">Vorab = letzter Stand vor Anpfiff ({H(src) or "keine Daten"}) · '
                  'Tief/Hoch = niedrigste und höchste Quote: vorab über alle Buchmacher und live, seit die App das Spiel abfragt (mit Minute) · '
                  'Value grau = Quote außerhalb 1,70–2,50: dort ist die Statistik zu ungenau · '
                  'Passt? = Statistik vs. Markt-Chance (Live-Quote ohne Marge): ✅ bis 5 Punkte Unterschied, 📈 Statistik sieht mehr (Value-Chance), 📉 Markt sieht mehr (Vorsicht) · '
                  'Value = Statistik-Chance × Live-Quote − 1 · '
                  'Eine stark gestiegene Quote ist nur dann gut, wenn die Statistik sie auch hergibt.</p></div>', unsafe_allow_html=True)


# ---------------- 📊 Spiel-Seite: Quoten vor dem Spiel vs. live + Verlauf übers ganze Spiel ----------------
@st.cache_resource
def live_hist_store():
    return {}


def add_live_snapshot(r, lv, pre):
    """Merkt sich bei jedem Aktualisieren Live-Quoten und Statistik-Chancen (solange die App offen ist)."""
    fid, m = r["fid"], r["m"]
    pm = {"1": m["o"]["pH"], "X": m["o"]["pD"], "2": m["o"]["pA"],
          "O2.5": p_model(m, "Over/Under", "Over", "2.5"), "U2.5": p_model(m, "Over/Under", "Under", "2.5"),
          "NG1": r["nh"], "NG0": r["p0"], "NG2": r["na"]}
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Europe/Berlin"))
    except Exception:
        now = datetime.now(timezone.utc)
    hist = live_hist_store().setdefault(fid, [])
    if pre and not any(h["phase"] == "pre" for h in hist):
        ko = r["f"]["fixture"].get("date")
        t0 = datetime.fromisoformat(ko) - timedelta(minutes=5) if ko else now - timedelta(minutes=r["minute"] + 20)
        hist.insert(0, {"t": t0.isoformat(timespec="seconds"), "phase": "pre", "min": 0, "q": dict(pre), "p": {}})
    if not hist or hist[-1].get("min") != r["minute"] or hist[-1]["q"] != lv:
        hist.append({"t": now.isoformat(timespec="seconds"), "phase": "live", "min": r["minute"], "q": dict(lv),
                     "p": {k: v for k, v in pm.items() if v is not None}, "score": f'{r["gh"]}:{r["ga"]}'})
        del hist[:-300]


def merged_history(fid):
    pts = []
    rec = load_odds_history(fid)
    if rec and rec.get("points"):
        pts += [dict(p, src_kind="rec") for p in rec["points"]]
    pts += [dict(p, src_kind="app") for p in live_hist_store().get(fid, [])]
    pts.sort(key=lambda p: p["t"])
    out = []
    for p in pts:   # doppelte Zeitpunkte (Rekorder + App) zusammenlegen
        if out and abs((datetime.fromisoformat(p["t"]) - datetime.fromisoformat(out[-1]["t"])).total_seconds()) < 90:
            out[-1] = {**out[-1], "q": {**out[-1]["q"], **p["q"]}, "p": {**out[-1].get("p", {}), **p.get("p", {})}}
            continue
        out.append(p)
    return out


def detail_body(bank):
    fid = st.session_state.get("detail_fid")
    try:
        f = fixture_fast(fid, _tick())
    except Exception:
        f = None
    if not f:   # Ersatz: aus der Liste aller Live-Spiele
        try:
            f = next((x for x in live_fixtures() if x["fixture"]["id"] == fid), None)
        except Exception as e:
            st.error(f"Spiel konnte nicht geladen werden: {e}")
            return
    if not f or f["fixture"]["status"].get("short") not in ("1H", "HT", "2H", "ET", "BT", "P", "LIVE", "INT", "SUSP"):
        st.markdown('<div class="wr-card"><b>Das Spiel läuft nicht mehr live</b> (abgepfiffen oder unterbrochen).</div>', unsafe_allow_html=True)
        return
    r = scan_one(f, f.get("statistics") or None)
    import time as _t
    st.markdown(f'<p class="wr-small" style="text-align:right;margin:0">Stand {berlin_now().strftime("%H:%M:%S")}</p>', unsafe_allow_html=True)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    st.markdown(ov_card(r, compact=True), unsafe_allow_html=True)
    # 🎯 Die EINE Wette für dieses Spiel – gleiche Regeln wie im Reiter „Tipps“
    try:
        qmin, qmax = st.session_state.get("tip_q", (TIP_QMIN, TIP_QMAX))
        _, cs = tip_candidates(f, None, qmin, qmax)
        tb = tip_best(cs)
    except Exception:
        cs, tb = [], None
    if tb:
        st.markdown(f'<div class="wr-status good" style="margin:4px 0 8px">🎯 <b>Tipp für dieses Spiel: {H(tb["lab"])} @ {de(tb["q"])}</b> · Chance {de(tb["p_st"] * 100, 0)} % · '
                    f'Value +{de(tb["v"], 1)} % · Abstand +{de(tb["gap"], 0)} Punkte</div>', unsafe_allow_html=True)
    elif r.get("has_stats"):
        near = max((c for c in cs if c["v_st"] > 0), key=lambda c: c["v_st"], default=None)
        why = ""
        if near:
            why = (f' Am nächsten dran: {H(near["lab"])} @ {de(near["q"])} (Value {de(near["v_st"], 1)} %'
                   + (f', Abstand {("+" if near["gap"] >= 0 else "") + de(near["gap"], 0)} Punkte' if near.get("gap") is not None else "") + ').')
        st.markdown(f'<div class="wr-status warn" style="margin:4px 0 8px">🎯 <b>Kein Tipp</b> nach deinen Regeln (Quote {de(qmin)}–{de(qmax)} · Value ≥ 5 % · Abstand 4–12).{why}</div>',
                    unsafe_allow_html=True)
    t_spiel, t_quote, t_bm, t_wette, t_form = st.tabs(["Spiel", "Quoten", "Anbieter", "Wette", "Form"])

    with t_spiel:      # Statistik & Verlauf
        if r["has_stats"]:
            st.markdown(threat_chart(r, True) + pressure_html(r) + chances_defense_html(r), unsafe_allow_html=True)
        else:
            st.markdown('<div class="wr-card">Für dieses Spiel gibt es keine Live-Statistik.</div>', unsafe_allow_html=True)

    with t_quote:      # Vorab vs. live
        pre_vs_live_block(r)
        if r.get("mh"):
            st.markdown('<div class="wr-h2">⏱️ 1. Halbzeit</div>', unsafe_allow_html=True)
            ht_pre_vs_live_block(r)

    with t_bm:         # Buchmacher: live (The Odds API) + vorab (API-Football)
        if st.toggle("📡 Live-Quoten von 10 Buchmachern", value=bool(ODDS_KEY), key=f"dt_oa_{fid}",
                     help="Kostet ca. 2 Credits pro Minute bei The Odds API."):
            live_books_block(f, r["minute"])
        with st.expander("🕒 Quoten vor dem Anpfiff je Buchmacher", expanded=not ODDS_KEY):
            try:
                bookie_block(f, prematch_odds(fid), compact=True)
            except Exception as e:
                st.warning(f"Buchmacher-Quoten nicht verfügbar: {e}")

    with t_wette:      # Stern + Wette speichern
        star_button(fid, f"dt_star_{fid}")
        try:
            lv_q = pick_live_main(live_odds(fid), r["gh"] + r["ga"])
            lv_q.update({"HT_" + k: v for k, v in pick_live_ht(live_odds(fid)).items()})
        except Exception:
            lv_q = {}
        bet_form(f, r["minute"], r["gh"], r["ga"], lv_q, bank, live=True, first_half=bool(r.get("mh")))

    with t_form:       # letzte 5 Spiele
        if st.toggle("Letzte 5 Spiele & Direktvergleich laden", key=f"dt_h_{fid}"):
            history_block(f)


def history_charts(pts, title, home, away, fid):
    if len(pts) < 2:
        st.markdown('<p class="wr-small">Der Verlauf füllt sich, solange diese Seite offen ist (Aktualisierung alle 90 Sek.). '
                    'Mit dem Quoten-Rekorder auf GitHub gibt es den kompletten Verlauf ab dem Vortag.</p>', unsafe_allow_html=True)
        if not pts:
            return
    markt = st.radio("Markt", ["Nächstes Tor", "1 / X / 2", "Über/Unter 2,5"], horizontal=True, key=f"dt_m_{fid}")
    keys = ["NG1", "NG0", "NG2"] if markt.startswith("Nächstes") else ["1", "X", "2"] if markt.startswith("1") else ["O2.5", "U2.5"]
    names = dict(QLAB, NG1=f"Nächstes Tor {home}", NG2=f"Nächstes Tor {away}", **{"1": f"1 {home}", "2": f"2 {away}"})
    try:
        import pandas as pd
        rows_q, rows_p = [], []
        for p in pts:
            t = pd.to_datetime(p["t"])
            rq = {"Zeit": t, **{names[k]: p["q"][k] for k in keys if p["q"].get(k) is not None}}
            if len(rq) > 1:
                rows_q.append(rq)
            rp = {"Zeit": t, **{names[k]: round(p["p"][k] * 100, 1) for k in keys if (p.get("p") or {}).get(k) is not None}}
            if len(rp) > 1:
                rows_p.append(rp)
        if len(rows_q) >= 2:
            st.markdown('<p class="wr-small"><b>Quote</b> (steigt = Buchmacher glaubt weniger daran)</p>', unsafe_allow_html=True)
            st.line_chart(pd.DataFrame(rows_q).set_index("Zeit").sort_index(), height=230)
        if len(rows_p) >= 2:
            st.markdown('<p class="wr-small"><b>Chance laut Statistik in %</b> (zum Vergleich mit der Quote)</p>', unsafe_allow_html=True)
            st.line_chart(pd.DataFrame(rows_p).set_index("Zeit").sort_index(), height=200)
    except Exception as e:
        st.markdown(f'<p class="wr-small">Diagramm nicht verfügbar: {H(str(e))}</p>', unsafe_allow_html=True)
    first, last = pts[0], pts[-1]
    li = ""
    for k in keys:
        a, b = first["q"].get(k), last["q"].get(k)
        if a and b:
            ch = (b / a - 1) * 100
            li += f'<li>{H(names[k])}: {de(a)} → {de(b)} ({"+" if ch >= 0 else ""}{de(ch, 0)} %)</li>'
    if li:
        st.markdown(f'<div class="wr-card"><b>Erster Wert → jetzt</b><ul style="margin:6px 0 0;padding-left:18px">{li}</ul>'
                    f'<p class="wr-small" style="margin:6px 0 0">{len(pts)} Messpunkte · Live-Punkte zeigen Spielminute und Stand im Rekorder/der App.</p></div>',
                    unsafe_allow_html=True)


def detail_page(bank):
    if st.button("‹ Zurück zur Übersicht", key="dt_back"):
        st.session_state["detail_fid"] = None
        st.rerun()
    SPEED = {"⚡ 15 Sek.": 15, "30 Sek.": 30, "60 Sek.": 60, "Aus": 0}
    wahl = st.radio("Aktualisieren", list(SPEED), horizontal=True, key="dt_speed")
    sec = SPEED[wahl]
    st.markdown(f'<p class="wr-small" style="margin-top:-6px">{"ca. " + str(2 * 3600 // sec) + " Abfragen/Std." if sec else "nur beim Öffnen"} · '
                'API-Football liefert etwa alle 15 Sek. neue Daten</p>', unsafe_allow_html=True)
    frag = getattr(st, "fragment", None)
    def body():
        import time as _t
        st.session_state["fast_tick"] = int(_t.time() // sec) if sec else 0
        try:
            detail_body(bank)
        finally:
            st.session_state["fast_tick"] = 0
    if sec and frag:
        frag(run_every=sec)(body)()
    else:
        body()


# ---------------- 🎾 Tennis (The Odds API): Pinnacle als faire Quote, alle Buchmacher + Betano ----------------
ODDS_BASE = "https://api.the-odds-api.com/v4"


@st.cache_data(ttl=3600, show_spinner=False)
def tennis_tournaments():
    r = requests.get(f"{ODDS_BASE}/sports", params={"apiKey": ODDS_KEY}, timeout=20)   # kostet keine Credits
    if r.status_code == 401:
        raise RuntimeError("The-Odds-API-Key wird nicht akzeptiert (Streamlit → Secrets → ODDS_API_KEY prüfen).")
    r.raise_for_status()
    return [x for x in r.json() if str(x.get("key", "")).startswith("tennis") and x.get("active")]


@st.cache_data(ttl=120, show_spinner=False)
def tennis_odds(sport_key, regions):
    r = requests.get(f"{ODDS_BASE}/sports/{sport_key}/odds", timeout=20,
                     params={"apiKey": ODDS_KEY, "regions": regions, "markets": "h2h", "oddsFormat": "decimal"})
    if r.status_code == 422:
        return [], r.headers.get("x-requests-remaining", "?")
    if r.status_code == 401:
        raise RuntimeError("Key ungültig oder Credits aufgebraucht.")
    r.raise_for_status()
    return r.json(), r.headers.get("x-requests-remaining", "?")


# ---------------- 📡 Live-Quoten von 10 Buchmachern (The Odds API), Pinnacle mit ⭐ ----------------
OA_BOOKS = ["pinnacle", "betano_de", "bwin_de", "tipico_de", "interwetten_de", "unibet_eu", "williamhill", "onexbet", "betfair_ex_eu", "marathonbet"]
OA_LEAGUES = {39: "soccer_epl", 40: "soccer_efl_champ", 41: "soccer_england_league1", 42: "soccer_england_league2", 45: "soccer_fa_cup",
              78: "soccer_germany_bundesliga", 79: "soccer_germany_bundesliga2", 80: "soccer_germany_liga3", 140: "soccer_spain_la_liga",
              141: "soccer_spain_segunda_division", 135: "soccer_italy_serie_a", 136: "soccer_italy_serie_b", 61: "soccer_france_ligue_one",
              62: "soccer_france_ligue_two", 88: "soccer_netherlands_eredivisie", 94: "soccer_portugal_primeira_liga", 144: "soccer_belgium_first_div",
              203: "soccer_turkey_super_league", 179: "soccer_spl", 218: "soccer_austria_bundesliga", 207: "soccer_switzerland_superleague",
              119: "soccer_denmark_superliga", 103: "soccer_norway_eliteserien", 113: "soccer_sweden_allsvenskan", 197: "soccer_greece_super_league",
              106: "soccer_poland_ekstraklasa", 2: "soccer_uefa_champs_league", 3: "soccer_uefa_europa_league", 848: "soccer_uefa_europa_conference_league",
              253: "soccer_usa_mls", 71: "soccer_brazil_campeonato", 128: "soccer_argentina_primera_division", 262: "soccer_mexico_ligamx",
              98: "soccer_japan_j_league", 292: "soccer_korea_kleague1", 188: "soccer_australia_aleague", 169: "soccer_china_superleague"}


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def oa_soccer_sports():
    r = requests.get(f"{ODDS_BASE}/sports", params={"apiKey": ODDS_KEY}, timeout=20)    # kostet keine Credits
    if r.status_code == 401:
        raise RuntimeError("The-Odds-API-Key wird nicht akzeptiert (Secrets → ODDS_API_KEY prüfen).")
    r.raise_for_status()
    return [x for x in r.json() if str(x.get("key", "")).startswith("soccer") and x.get("active")]


def oa_sport_for(f):
    sports = oa_soccer_sports()
    keys = {x["key"] for x in sports}
    k = OA_LEAGUES.get(f["league"]["id"])
    if k in keys:
        return k
    want = set(toks(f["league"].get("name", ""))) | set(toks(f["league"].get("country", "")))
    best, bk = 0, None
    for x in sports:
        have = set(toks(x.get("title", ""))) | set(toks(x.get("description", ""))) | set(toks(x["key"].replace("_", " ")))
        sc = len(want & have)
        if sc > best:
            best, bk = sc, x["key"]
    return bk if best >= 2 else None


@st.cache_resource
def _oa_flags():
    return {"use_regions": False}


@st.cache_data(ttl=75, show_spinner=False)
def oa_odds(sport_key, tick):
    base = {"apiKey": ODDS_KEY, "markets": "h2h,totals", "oddsFormat": "decimal"}
    fl = _oa_flags()
    r = None
    if not fl["use_regions"]:
        r = requests.get(f"{ODDS_BASE}/sports/{sport_key}/odds", params={**base, "bookmakers": ",".join(OA_BOOKS)}, timeout=20)
    if r is None or r.status_code == 422:      # Buchmacher-Name unbekannt -> ab jetzt Regionen EU + DE
        fl["use_regions"] = True
        r = requests.get(f"{ODDS_BASE}/sports/{sport_key}/odds", params={**base, "regions": "eu,de"}, timeout=20)
    if r.status_code == 401:
        raise RuntimeError("Key ungültig oder Credits aufgebraucht.")
    r.raise_for_status()
    return r.json(), r.headers.get("x-requests-remaining", "?"), r.headers.get("x-requests-last", "?")


def _name_sim(a, b):
    import difflib
    ta, tb = set(toks(a)), set(toks(b))
    tok = len(ta & tb) / max(1, min(len(ta), len(tb))) if ta and tb else 0
    return max(tok, difflib.SequenceMatcher(None, norm(a), norm(b)).ratio())


def oa_find_event(events, f):
    h, a = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    best, ev = 0, None
    for e in events:
        sh, sa = _name_sim(h, e.get("home_team", "")), _name_sim(a, e.get("away_team", ""))
        if min(sh, sa) >= 0.5 and sh + sa > best:
            best, ev = sh + sa, e
    return ev


def oa_markets(ev):
    """-> {gruppe: {auswahl: [(quote, buchmacher-name, ist_pinnacle)]}} für 1X2 und Über/Unter (alle Linien)."""
    out = {}
    home, away = ev.get("home_team"), ev.get("away_team")
    for bk in ev.get("bookmakers", []):
        title, pin = bk.get("title", bk.get("key", "?")), bk.get("key") == "pinnacle"
        for mk in bk.get("markets", []):
            for o in mk.get("outcomes", []):
                q = fnum(o.get("price"))
                if not q or q <= 1:
                    continue
                if mk.get("key") == "h2h":
                    k = "1" if o.get("name") == home else "2" if o.get("name") == away else "X" if norm(o.get("name")) == "draw" else None
                    if k:
                        out.setdefault("1X2", {}).setdefault(k, []).append((q, title, pin))
                elif mk.get("key") == "totals" and o.get("point") is not None and round(float(o["point"]) * 2) % 2 == 1 \
                        and abs(float(o["point"]) * 2 - round(float(o["point"]) * 2)) < 1e-6:     # nur x,5-Linien
                    g = f"OU:{float(o['point']):g}"
                    k = "O" if norm(o.get("name")) == "over" else "U"
                    out.setdefault(g, {}).setdefault(k, []).append((q, title, pin))
    return out


def live_books_block(f, minute=None):
    st.markdown('<div class="wr-h2">📡 Live-Quoten: 10 Buchmacher</div>', unsafe_allow_html=True)
    if not ODDS_KEY:
        st.markdown('<div class="wr-card"><b>Dafür brauchst du einen Key von The Odds API</b> (gratis: 500 Abfragen/Monat).'
                    '<ol style="margin:8px 0 0;padding-left:18px"><li>Auf the-odds-api.com registrieren und Key kopieren.</li>'
                    '<li>Streamlit → deine App → ⋮ → Settings → Secrets: <code>ODDS_API_KEY = "dein-key"</code> → Save.</li>'
                    '<li>Key nie in den Chat oder ins GitHub-Repo schreiben.</li></ol></div>', unsafe_allow_html=True)
        return
    import time as _t
    try:
        sk = oa_sport_for(f)
    except Exception as e:
        st.warning(f"The Odds API: {e}")
        return
    if not sk:
        st.markdown(f'<div class="wr-card">Die Liga <b>{H(f["league"].get("name", ""))}</b> ({H(f["league"].get("country", ""))}) gibt es bei The Odds API nicht '
                    '– Live-Quoten mehrerer Buchmacher nur für größere Ligen.</div>', unsafe_allow_html=True)
        return
    try:
        events, left, last = oa_odds(sk, int(_t.time() // 60))
    except Exception as e:
        st.warning(f"Live-Quoten nicht geladen: {e}")
        return
    st.session_state["odds_left"] = left
    ev = oa_find_event(events, f)
    if not ev or not ev.get("bookmakers"):
        st.markdown('<div class="wr-card">Für dieses Spiel hat The Odds API gerade keine Quoten (Markt evtl. kurz gesperrt, z. B. nach einem Tor).'
                    f'<p class="wr-small" style="margin:6px 0 0">Credits übrig: {H(left)}</p></div>', unsafe_allow_html=True)
        return
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    mk = oa_markets(ev)
    nb = len({b.get("key") for b in ev["bookmakers"]})
    groups = (["1X2"] if "1X2" in mk else []) + sorted([g for g in mk if g.startswith("OU:")],
                                                      key=lambda g: (-sum(len(v) for v in mk[g].values()), float(g[3:])))[:3]
    tips = []
    for g in groups:
        sels = mk[g]
        pin = {k: next((q for q, _, p in v if p), None) for k, v in sels.items()}
        fair = None
        if all(pin.values()) and len(pin) >= 2:
            s_ = sum(1 / q for q in pin.values())
            fair = {k: (1 / q) / s_ for k, q in pin.items()}
        order = ["1", "X", "2"] if g == "1X2" else ["O", "U"]
        body = ""
        pmax = max(fair.values()) if fair else None
        for k in [x for x in order if x in sels]:
            qs = sorted(sels[k], key=lambda x: -x[0])
            best_q, best_b, _ = qs[0]
            p = fair.get(k) if fair else None
            val = (p * best_q - 1) * 100 if p else None
            lab = ({"1": f"Sieg {home}", "X": "Unentschieden", "2": f"Sieg {away}"}[k] if g == "1X2"
                   else ("Über " if k == "O" else "Unter ") + de(float(g[3:]), 1) + " Tore")
            if val is not None and val >= VALUE_MIN and Q_MIN <= best_q <= Q_MAX:
                tips.append(f"✅ {lab} @ {de(best_q)} bei {best_b} · Value +{de(val, 1)} % gegen Pinnacle")
            star = " ⭐" if p and pmax and abs(p - pmax) < 1e-9 else ""
            chips = "".join(
                f'<span style="display:inline-block;margin:3px 4px 0 0;padding:3px 8px;border-radius:8px;font-size:.85rem;'
                f'border:1px solid {"#C9A227" if pn else "var(--line)"};background:{"#FFF6D6" if pn else ("#E8F5EC" if q == best_q else "#fff")};'
                f'font-weight:{700 if pn or q == best_q else 500}">{H(b)} {de(q)}</span>' for q, b, pn in qs)
            vcol = "var(--mut)" if val is None or not (Q_MIN <= best_q <= Q_MAX) else "var(--good)" if val >= VALUE_MIN else "var(--bad)" if val < 0 else "inherit"
            body += ('<div style="padding:8px 0;border-top:1px solid var(--line)">'
                     f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline"><b>{H(lab)}{star}</b>'
                     f'<span style="white-space:nowrap"><b style="font-size:1.15rem;color:var(--good)">{de(best_q)}</b> <span class="wr-small">{H(best_b)}</span></span></div>'
                     f'<div class="wr-small">Chance <b>{de(p * 100, 0) + " %" if p else "–"}</b> · faire Quote {de(1 / p) if p else "–"} · '
                     f'Pinnacle <b style="color:#8A6A00">{de(pin[k]) if pin.get(k) else "–"}</b> · '
                     f'Value <b style="color:{vcol}">{(("+" if val >= 0 else "") + de(val, 1) + " %") if val is not None else "–"}</b></div>'
                     f'<div>{chips}</div></div>')
        title = "Sieg / Unentschieden" if g == "1X2" else f"Über/Unter {de(float(g[3:]), 1)} Tore"
        st.markdown(f'<div class="wr-card"><b>{H(title)}</b> <span class="wr-small">· faire Quote aus {"Pinnacle" if fair else "– (Pinnacle fehlt)"} · live</span>{body}</div>', unsafe_allow_html=True)
    upd = ""
    try:
        lu = max(b.get("last_update", "") for b in ev["bookmakers"])
        upd = f" · Stand {datetime.fromisoformat(lu.replace('Z', '+00:00')).astimezone(berlin_now().tzinfo).strftime('%H:%M:%S')}"
    except Exception:
        pass
    st.markdown(("".join(f'<p style="margin:6px 0">{H(t)}</p>' for t in tips) if tips else "")
                + f'<p class="wr-small">⭐ = wahrscheinlichster Ausgang im Markt · grün = beste Quote · gold = Pinnacle (faire Quote, Chance ohne Marge) · Value = beste Quote gegen Pinnacle. '
                  f'{nb} Buchmacher · aktualisiert jede Minute · bis 40 Sek. Verzögerung{upd} · Credits übrig: {H(left)} (diese Abfrage: {H(last)})</p>',
                unsafe_allow_html=True)


# ---------------- ✅✅✅ Dreifach-Check: Statistik + Pinnacle + normale Quote ----------------
def pick_live_all(od):
    """API-Football Live-Quoten -> {("1X2","1"): q, ("OU:2.5","O"): q, ...} (alle Über/Unter-Linien)"""
    out = {}
    if not od:
        return out
    for bet in od[0].get("odds", []):
        name = norm(bet.get("name", ""))
        for v in bet.get("values", []):
            if v.get("suspended"):
                continue
            val, q = norm(v.get("value", "")), fnum(v.get("odd"))
            if not q or q <= 1:
                continue
            if re.search(r"^(fulltime result|match winner|1x2)$", name):
                k = {"home": "1", "draw": "X", "away": "2"}.get(val)
                if k:
                    out[("1X2", k)] = q
            elif re.search(r"^(over/under line|over/under|match goals)$", name) and val in ("over", "under"):
                ln = fnum(v.get("handicap"))
                if ln is not None and abs(ln * 2 - round(ln * 2)) < 1e-6 and round(ln * 2) % 2 == 1:   # nur x,5-Linien (keine asiatischen 3,75/4,0)
                    out[(f"OU:{ln:g}", "O" if val == "over" else "U")] = q
    return out


def triple_game(f, sport_key, events):
    r = scan_one(f)
    if not r.get("has_stats"):
        return None
    m, fid = r["m"], r["fid"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    ev = oa_find_event(events, f) if events else None
    mk = oa_markets(ev) if ev else {}
    try:
        af = pick_live_all(live_odds(fid))
    except Exception:
        af = {}
    rows = []
    groups = set(g for g, _ in af) | set(mk)
    for g in groups:
        sels = ["1", "X", "2"] if g == "1X2" else ["O", "U"]
        pin = {k: next((q for q, _, p in mk.get(g, {}).get(k, []) if p), None) for k in sels}
        fair = None
        if all(pin.values()):
            s_ = sum(1 / q for q in pin.values())
            if 1.0 < s_ < 1.15:
                fair = {k: (1 / q) / s_ for k, q in pin.items()}
        for k in sels:
            bet = next(((q, t) for q, t, _ in mk.get(g, {}).get(k, []) if "betano" in norm(t)), None)
            q, src = (bet[0], "Betano") if bet else ((af.get((g, k)), "Live-Quote") if af.get((g, k)) else (None, None))
            if not q:
                continue
            if g == "1X2":
                p_st = p_model(m, "Match Winner", {"1": "home", "X": "draw", "2": "away"}[k], None)
                lab = {"1": f"Sieg {home}", "X": "Unentschieden", "2": f"Sieg {away}"}[k]
            else:
                ln = g[3:]
                p_st = p_model(m, "Over/Under", "Over" if k == "O" else "Under", ln)
                lab = ("Über " if k == "O" else "Unter ") + de(float(ln), 1) + " Tore"
            if p_st is None or p_st <= 0.01 or p_st >= 0.995:
                continue
            p_pin = fair.get(k) if fair else None
            v_st = (p_st * q - 1) * 100
            v_pin = (p_pin * q - 1) * 100 if p_pin else None
            ok_st = v_st >= VALUE_MIN
            ok_pin = v_pin is not None and v_pin >= 0
            ok_q = Q_MIN <= q <= Q_MAX
            n = ok_st + ok_pin + ok_q
            if n >= 2:
                rows.append({"lab": lab, "q": q, "src": src, "p_st": p_st, "p_pin": p_pin, "pin_q": pin.get(k), "v_st": v_st, "v_pin": v_pin,
                             "ok": (ok_st, ok_pin, ok_q), "n": n})
    if not rows:
        return {"r": r, "rows": [], "pin": bool(fair_any(mk))}
    rows.sort(key=lambda x: (-x["n"], -(x["v_pin"] if x["v_pin"] is not None else -99), -x["v_st"]))
    return {"r": r, "rows": rows, "pin": bool(mk)}


def fair_any(mk):
    return bool(mk)


def _tick_html(ok, txt):
    return (f'<div style="padding:4px 8px;border-radius:8px;font-size:.85rem;background:{"#E8F5EC" if ok else "#FBEAEA"};'
            f'color:{"var(--good)" if ok else "var(--bad)"}">{"✓" if ok else "✗"} {txt}</div>')


def triple_card(g, row):
    r = g["r"]
    f = r["f"]
    ok_st, ok_pin, ok_q = row["ok"]
    allok = all(row["ok"])
    t_st = f'📊 Statistik {de(row["p_st"] * 100, 0)} % · Value {("+" if row["v_st"] >= 0 else "") + de(row["v_st"], 1)} %'
    t_pin = (f'📌 Pinnacle {de(row["p_pin"] * 100, 0)} % (fair {de(1 / row["p_pin"])}) · {("+" if row["v_pin"] >= 0 else "") + de(row["v_pin"], 1)} %'
             if row["p_pin"] else "📌 Pinnacle: keine Live-Quote")
    t_q = f'💶 Quote {de(row["q"])} ({H(row["src"])}) {"im Plan 1,70–2,50" if ok_q else "außerhalb 1,70–2,50"}'
    return (f'<div class="wr-card" style="margin-bottom:10px;border:2px solid {"var(--good)" if allok else "#E0A800"}">'
            f'<div class="wr-small">{r["minute"]}\' · {H(f["league"].get("name", ""))}</div>'
            f'<h4 style="margin:2px 0 6px">{H(f["teams"]["home"]["name"])} {r["gh"]}:{r["ga"]} {H(f["teams"]["away"]["name"])}</h4>'
            f'<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px"><b style="font-size:1.1rem">{"✅ " if allok else "⚠️ "}{H(row["lab"])}</b>'
            f'<b style="font-size:1.3rem">{de(row["q"])}</b></div>'
            f'<div style="display:grid;gap:4px;margin-top:6px">{_tick_html(ok_st, t_st)}{_tick_html(ok_pin, t_pin)}{_tick_html(ok_q, t_q)}</div>'
            f'<div class="wr-small" style="margin-top:6px">{"Alle 3 passen – Einsatz laut Plan (2 % Bankroll)." if allok else f"{row[chr(110)]} von 3 passen – nur beobachten."}</div></div>')


def triple_body(bank):
    import time as _t
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    alle = st.session_state.get("tri_alle", False)
    fen = st.session_state.get("tri_fenster", "Minute 55–80 (deine Regel)")
    lo, hi = (MIN_FROM, MIN_TO) if fen.startswith("Minute 55") else (1, 130)
    cand = [f for f in fx if (alle or f["league"].get("id") in TOP_LIGEN) and lo <= int(f["fixture"]["status"].get("elapsed") or 0) <= hi
            and f["fixture"]["status"].get("short") not in ("HT", "BT", "P")]
    cand = sorted(cand, key=lambda f: f["league"].get("id") not in TOP_LIGEN)[:20]
    if not ODDS_KEY:
        st.markdown('<div class="wr-status warn">⚠️ Ohne <b>ODDS_API_KEY</b> (The Odds API) gibt es keine Live-Pinnacle-Quote → kein Spiel kann alle 3 Häkchen bekommen. '
                    'Key in Streamlit → Settings → Secrets eintragen.</div>', unsafe_allow_html=True)
    if not cand:
        st.markdown(f'<div class="es"><div class="i">⚽</div><div class="t">Gerade kein passendes Spiel</div>'
                    f'<div class="x">{len(fx)} Spiele weltweit live. „Alle Ligen“ oder „Alle Minuten“ wählen.</div></div>', unsafe_allow_html=True)
        return
    # Pinnacle/Betano: 1 Abfrage pro Liga (alle 2 Min. neu)
    events_by_key, keys, left = {}, {}, "?"
    if ODDS_KEY:
        for f in cand:
            try:
                keys[f["fixture"]["id"]] = oa_sport_for(f)
            except Exception:
                keys[f["fixture"]["id"]] = None
        for sk in {k for k in keys.values() if k}:
            try:
                events_by_key[sk], left, _ = oa_odds(sk, int(_t.time() // 120))
            except Exception as e:
                st.warning(f"The Odds API ({sk}): {e}")
    res = []
    with st.spinner(f"Prüfe Statistik, Pinnacle und Quote in {len(cand)} Spielen …"):
        for f in cand:
            try:
                sk = keys.get(f["fixture"]["id"])
                g = triple_game(f, sk, events_by_key.get(sk))
                if g:
                    res.append(g)
            except Exception:
                pass
    full = [(g, row) for g in res for row in g["rows"] if row["n"] == 3]
    two = [(g, row) for g in res for row in g["rows"] if row["n"] == 2]
    full.sort(key=lambda x: -(x[1]["v_pin"] or 0))
    n_pin = sum(1 for g in res if g["pin"])
    st.markdown(f'<p class="wr-small">{len(cand)} Spiele geprüft · {len(res)} mit Statistik · {n_pin} mit Live-Pinnacle · '
                f'The-Odds-API-Credits übrig: {H(left)} · {len(events_by_key)} Liga-Abfragen à 2 Credits</p>', unsafe_allow_html=True)
    st.markdown(f'<div class="wr-h2">✅ Alle 3 passen ({len(full)})</div>', unsafe_allow_html=True)
    if full:
        for g, row in full:
            st.markdown(triple_card(g, row), unsafe_allow_html=True)
            if st.button("📊 Spiel öffnen ›", key=f"tri_open_{g['r']['fid']}_{row['lab']}", use_container_width=True):
                st.session_state["detail_fid"] = g["r"]["fid"]
                st.rerun()
    else:
        st.markdown('<div class="wr-status bad">Gerade passt bei keinem Spiel alles zusammen. Lieber warten als eine schwächere Wette nehmen.</div>',
                    unsafe_allow_html=True)
    if two:
        with st.expander(f"⚠️ 2 von 3 passen ({len(two)}) – nur beobachten"):
            st.markdown("".join(triple_card(g, row) for g, row in two[:15]), unsafe_allow_html=True)
    st.markdown('<p class="wr-small"><b>Die 3 Prüfungen:</b> 📊 Statistik – dein Modell sieht mind. 5 % Value bei dieser Quote · '
                '📌 Pinnacle – die Quote liegt über der fairen Pinnacle-Live-Quote (ohne Marge) · 💶 Quote – Betano (sonst normale Live-Quote) liegt in deinem Plan 1,70–2,50. '
                'Pinnacle live nur für größere Ligen. Wetten ab 18.</p>', unsafe_allow_html=True)


def triple_tab(bank):
    c1, c2 = st.columns(2)
    with c1:
        st.toggle("Alle Ligen", value=False, key="tri_alle")
    with c2:
        auto = st.toggle("Auto alle 3 Min.", value=False, key="tri_auto",
                         help="Kostet bei jeder Prüfung ca. 2 Credits pro Liga bei The Odds API.")
    st.radio("Zeitfenster", ["Minute 55–80 (deine Regel)", "Alle Minuten"], horizontal=True, key="tri_fenster")
    frag = getattr(st, "fragment", None)
    if auto and frag:
        frag(run_every=180)(triple_body)(bank)
    elif st.button("✅ Jetzt prüfen", type="primary", use_container_width=True, key="tri_btn") or st.session_state.get("tri_shown"):
        st.session_state["tri_shown"] = True
        triple_body(bank)


# ---------------- 🎯 TIPPS: alles in einem – pro Spiel genau 1 Wette ----------------
TIP_QMIN, TIP_QMAX = 1.70, 2.50
GAP_MIN, GAP_MAX, GAP_WARN = 4, 12, 15     # Abstand Statistik − Markt in Prozentpunkten


def tip_candidates(f, events, qmin, qmax):
    """Alle Wetten eines Spiels prüfen (Statistik + Pinnacle + Quote) -> Liste von Kandidaten"""
    r = scan_one(f)
    if not r.get("has_stats"):
        return r, []
    m, fid = r["m"], r["fid"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    ev = oa_find_event(events, f) if events else None
    mk = oa_markets(ev) if ev else {}
    try:
        od = live_odds(fid)
        af = pick_live_all(od)
        lvm = pick_live_main(od, r["gh"] + r["ga"])
    except Exception:
        af, lvm = {}, {}
    for k in ("NG1", "NG0", "NG2"):
        if lvm.get(k):
            af[("NG", k[2])] = lvm[k]
    cands = []
    groups = set(g for g, _ in af) | set(mk)
    for g in groups:
        sels = ["1", "X", "2"] if g == "1X2" else ["1", "0", "2"] if g == "NG" else ["O", "U"]
        mq = {k: af.get((g, k)) for k in sels}
        if g == "NG" and lvm.get("NG_2WAY"):
            mq = {k: mq[k] for k in ("1", "2")}
        pmk = {}
        if all(mq.values()):
            s_m = sum(1 / q for q in mq.values())
            if 0.98 < s_m < 1.35:
                pmk = {k: (1 / q) / s_m for k, q in mq.items()}
        pin = {k: next((q for q, _, p in mk.get(g, {}).get(k, []) if p), None) for k in sels}
        fair = None
        if all(pin.values()):
            s_ = sum(1 / q for q in pin.values())
            if 1.0 < s_ < 1.15:
                fair = {k: (1 / q) / s_ for k, q in pin.items()}
        for k in sels:
            bet = next(((q, t) for q, t, _ in mk.get(g, {}).get(k, []) if "betano" in norm(t)), None)
            q, src = (bet[0], "Betano") if bet else ((af.get((g, k)), "Live-Quote") if af.get((g, k)) else (None, None))
            if not q or not (qmin <= q <= qmax):
                continue
            if g == "1X2":
                p_st = p_model(m, "Match Winner", {"1": "home", "X": "draw", "2": "away"}[k], None)
                lab, code = {"1": f"Sieg {home}", "X": "Unentschieden", "2": f"Sieg {away}"}[k], f"1X2:{k}"
            elif g == "NG":
                p_st = p_model(m, "Next Goal", {"1": "Home", "0": "No Goal", "2": "Away"}[k], None)
                if lvm.get("NG_2WAY") and k != "0" and p_st is not None and (1 - m["p0"]) > 0.01:
                    p_st = p_st / (1 - m["p0"])
                lab, code = {"1": f"Nächstes Tor {home}", "0": "Kein Tor mehr", "2": f"Nächstes Tor {away}"}[k], f"NG:{k}"
            else:
                ln = g[3:]
                p_st = p_model(m, "Over/Under", "Over" if k == "O" else "Under", ln)
                lab, code = ("Über " if k == "O" else "Unter ") + de(float(ln), 1) + " Tore", f"OU:{k}:{float(ln):g}"
            if p_st is None or not (0.02 < p_st < 0.98):
                continue
            p_pin = fair.get(k) if fair else None
            p = (p_st + p_pin) / 2 if p_pin else p_st
            v_st, v = (p_st * q - 1) * 100, (p * q - 1) * 100
            v_pin = (p_pin * q - 1) * 100 if p_pin else None
            p_mk = pmk.get(k)
            gap = (p_st - p_mk) * 100 if p_mk is not None else None
            cands.append({"lab": lab, "code": code, "q": q, "src": src, "p": p, "p_st": p_st, "p_pin": p_pin, "p_mk": p_mk, "gap": gap,
                          "ng2": g == "NG" and bool(lvm.get("NG_2WAY")),
                          "v": v, "v_st": v_st, "v_pin": v_pin, "ok_st": v_st >= VALUE_MIN, "ok_pin": (v_pin >= 0) if v_pin is not None else None,
                          "ok_gap": gap is not None and GAP_MIN <= gap <= GAP_MAX})
    return r, cands


def tip_best(cands):
    """Die EINE Wette pro Spiel: Statistik ✓, Pinnacle ✓ (wenn vorhanden), Gesamt-Value ≥ 3 %."""
    ok = [c for c in cands if c["ok_st"] and c["ok_gap"]]
    if not ok:
        return None
    ok.sort(key=lambda c: c["v"], reverse=True)
    return ok[0]


MKT_VMIN = 3.0      # Markt-Tipp: Betano mind. 3 % über fairer Pinnacle-Quote


def mkt_candidate(f, events, qmin, qmax):
    """Spiel ohne Statistik: Betano (sonst bester Buchmacher) gegen faire Live-Pinnacle-Quote."""
    ev = oa_find_event(events, f) if events else None
    if not ev:
        return None
    mk = oa_markets(ev)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    best = None
    for g, sels_d in mk.items():
        sels = ["1", "X", "2"] if g == "1X2" else ["O", "U"]
        pin = {k: next((q for q, _, p in sels_d.get(k, []) if p), None) for k in sels}
        if not all(pin.values()):
            continue
        s_ = sum(1 / q for q in pin.values())
        if not 1.0 < s_ < 1.12:
            continue
        for k in sels:
            p = (1 / pin[k]) / s_
            offers = [(q, t) for q, t, pn in sels_d.get(k, []) if not pn]
            bet = next(((q, t) for q, t in offers if "betano" in norm(t)), None) or (max(offers) if offers else None)
            if not bet or not (qmin <= bet[0] <= qmax):
                continue
            v = (p * bet[0] - 1) * 100
            if v < MKT_VMIN:
                continue
            lab = ({"1": f"Sieg {home}", "X": "Unentschieden", "2": f"Sieg {away}"}[k] if g == "1X2"
                   else ("Über " if k == "O" else "Unter ") + de(float(g[3:]), 1) + " Tore")
            code = f"1X2:{k}" if g == "1X2" else f"OU:{k}:{float(g[3:]):g}"
            c = {"lab": lab, "code": code, "q": bet[0], "src": bet[1], "p": p, "p_st": p, "pin_q": pin[k], "fair": 1 / p, "v": v,
                 "gap": None, "mkt": True, "betano": "betano" in norm(bet[1])}
            if best is None or (c["betano"], c["v"]) > (best["betano"], best["v"]):
                best = c
    return best


def mkt_card(r, c, bank):
    f = r["f"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    stake = round(bank * 0.02, 2)
    return (f'<div class="wr-card oc" style="border:2px solid #4A6FA5;margin-bottom:6px">'
            f'<div class="oc-top"><span class="oc-min">{r["minute"]}\'</span><span class="oc-lg">{H(f["league"].get("name", ""))}</span>'
            f'<span class="oc-tag" style="background:#E6EEF8;color:#2D4F80">📌 Markt-Tipp</span></div>'
            f'<div class="oc-score"><span class="h">{H(home)}</span><b>{r["gh"]}:{r["ga"]}</b><span class="a">{H(away)}</span></div>'
            f'<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;background:#F5F3F0;border-radius:12px;padding:10px 12px">'
            f'<div><div class="wr-small" style="text-transform:uppercase;letter-spacing:.05em;font-weight:600">Die Wette</div><b style="font-size:1.15rem">{H(c["lab"])}</b></div>'
            f'<div style="text-align:right"><b style="font-size:1.6rem;font-family:var(--d)">{de(c["q"])}</b><div class="wr-small">{H(c["src"])}</div></div></div>'
            f'<div class="oc-tiles" style="margin-top:8px"><div><span>Chance</span><b>{de(c["p"] * 100, 0)} %</b><small>laut Pinnacle</small></div>'
            f'<div><span>Faire Quote</span><b>{de(c["fair"])}</b><small>Pinnacle {de(c["pin_q"])}</small></div>'
            f'<div><span>Value</span><b style="color:var(--good)">+{de(c["v"], 1)} %</b><small>Einsatz {de(stake)} €</small></div></div>'
            f'<p class="wr-small" style="margin:8px 0 0">Kein Live-Statistik-Modell – nur Markt: {H(c["src"])} bietet mehr als die faire Pinnacle-Quote.'
            f'{"" if c["betano"] else " Betano hat diese Quote gerade nicht – bei Betano prüfen, ob sie mind. " + de(c["fair"] * 1.03) + " bietet."}</p></div>')


def tip_card(r, c, bank, idx):
    f = r["f"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    strong = c["v"] >= 10
    stake = round(bank * 0.02, 2)
    chk = lambda ok, txt: (f'<div style="padding:4px 8px;border-radius:8px;font-size:.84rem;background:{"#E8F5EC" if ok else "#F3F1EE"};'
                           f'color:{"var(--good)" if ok else "var(--mut)"}">{"✓" if ok else "–"} {txt}</div>')
    st_txt = "Statistik " + de(c["p_st"] * 100, 0) + " % · +" + de(c["v_st"], 1) + " %"
    gap_txt = ("Abstand zum Markt +" + de(c["gap"], 0) + " Punkte (Markt " + de(c["p_mk"] * 100, 0) + " %) · Ziel 4–12") if c.get("gap") is not None else "Abstand zum Markt: –"
    q_txt = "Quote " + de(c["q"]) + " ≥ " + de(st.session_state.get("tip_q", (TIP_QMIN, TIP_QMAX))[0])
    pin_txt = (f'Pinnacle {de(c["p_pin"] * 100, 0)} % · {("+" if c["v_pin"] >= 0 else "") + de(c["v_pin"], 1)} %' if c["p_pin"] is not None
               else "Pinnacle: keine Live-Quote")
    return (f'<div class="wr-card oc" style="border:2px solid {"var(--good)" if strong else "#E0A800"};margin-bottom:6px">'
            f'<div class="oc-top"><span class="oc-min">{r["minute"]}\'</span><span class="oc-lg">{H(f["league"].get("name", ""))}</span>'
            f'<span class="oc-tag {"go" if strong else ""}" style="{"" if strong else "background:#FFF3D1;color:#8A5A00"}">{"✅ Stark" if strong else "👍 Gut"}</span></div>'
            f'<div class="oc-score"><span class="h">{H(home)}</span><b>{r["gh"]}:{r["ga"]}</b><span class="a">{H(away)}</span></div>'
            f'<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;background:#F5F3F0;border-radius:12px;padding:10px 12px">'
            f'<div><div class="wr-small" style="text-transform:uppercase;letter-spacing:.05em;font-weight:600">Die Wette</div>'
            f'<b style="font-size:1.15rem">{H(c["lab"])}</b></div>'
            f'<div style="text-align:right"><b style="font-size:1.6rem;font-family:var(--d)">{de(c["q"])}</b><div class="wr-small">{H(c["src"])}</div></div></div>'
            f'<div class="oc-tiles" style="margin-top:8px"><div><span>Chance</span><b>{de(c["p"] * 100, 0)} %</b><small>fair {de(1 / c["p"])}</small></div>'
            f'<div><span>Value</span><b style="color:var(--good)">+{de(c["v"], 1)} %</b><small>laut Statistik</small></div>'
            f'<div><span>Einsatz</span><b>{de(stake)} €</b><small>2 % Bankroll</small></div></div>'
            f'<div style="display:grid;gap:4px;margin-top:8px">'
            + chk(c["ok_st"], st_txt) + chk(c.get("ok_gap"), gap_txt) + chk(True, q_txt) + '</div></div>')


def tip_save(r, c, bank):
    f = r["f"]
    fid = r["fid"]
    data = store_get()
    if any(b["fid"] == fid and b["code"] == c["code"] for b in data["bets"]):
        return "schon gespeichert"
    data["bets"].append({
        "id": f"{fid}-{__import__('uuid').uuid4().hex[:8]}", "fid": fid, "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "home": f["teams"]["home"]["name"], "away": f["teams"]["away"]["name"], "hid": f["teams"]["home"]["id"],
        "league": f["league"].get("name", ""), "kickoff": f["fixture"].get("date", ""), "code": c["code"], "label": c["lab"],
        "q": round(c["q"], 2), "stake": round(bank * 0.02, 2), "book": c["src"], "live": True, "minute": r["minute"],
        "score_at": [r["gh"], r["ga"]], "status": "offen", "result": None})
    if fid not in data["follow"]:
        data["follow"].append(fid)
    return "gespeichert" if store_save() else "gespeichert (nur bis App-Neustart)"


def tips_body(bank):
    import time as _t
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    qmin, qmax = st.session_state.get("tip_q", (TIP_QMIN, TIP_QMAX))
    only_win = st.session_state.get("tip_win", True)
    alle = st.session_state.get("tip_alle", True)
    cand = [f for f in fx if f["fixture"]["status"].get("short") in ("1H", "2H")
            and (alle or f["league"].get("id") in TOP_LIGEN)
            and (not only_win or MIN_FROM <= int(f["fixture"]["status"].get("elapsed") or 0) <= MIN_TO)]
    cand = sorted(cand, key=lambda f: f["league"].get("id") not in TOP_LIGEN)[:OV_MAX_STATS]
    if not cand:
        st.markdown(f'<div class="es"><div class="i">⚽</div><div class="t">Gerade kein Spiel im Wettfenster</div>'
                    f'<div class="x">{len(fx)} Spiele live. Tipps gibt es in Minute {MIN_FROM}–{MIN_TO} – oder Schalter „Nur Minute {MIN_FROM}–{MIN_TO}“ aus.</div></div>',
                    unsafe_allow_html=True)
        return
    events_by_key, keys = {}, {}      # Pinnacle (The Odds API) vorerst aus
    tips, n_stats, warn, nostat = [], 0, [], []
    for f in cand:
        try:
            r, cs = tip_candidates(f, events_by_key.get(keys.get(f["fixture"]["id"])), qmin, qmax)
        except Exception:
            continue
        n_stats += bool(r.get("has_stats"))
        if not r.get("has_stats"):
            nostat.append((f, r))
        b = tip_best(cs)
        if b:
            tips.append((r, b))
        else:
            sus = [c for c in cs if c["ok_st"] and c.get("gap") is not None and c["gap"] > GAP_WARN]
            if sus:
                warn.append((r, max(sus, key=lambda c: c["gap"])))
    tips.sort(key=lambda x: x[1]["v"], reverse=True)
    # 📌 Markt-Tipps für Spiele ohne Statistik: Betano gegen Live-Pinnacle (The Odds API)
    mtips, left, n_mk = [], None, 0
    if nostat and ODDS_KEY and st.session_state.get("tip_mkt", True):
        keys = {}
        for f, r in nostat:
            try:
                keys[r["fid"]] = oa_sport_for(f)
            except Exception:
                keys[r["fid"]] = None
        evs = {}
        for sk in {k for k in keys.values() if k}:
            try:
                evs[sk], left, _ = oa_odds(sk, int(_t.time() // 300))
            except Exception:
                pass
        n_mk = sum(1 for f, r in nostat if keys.get(r["fid"]) in evs)
        for f, r in nostat:
            c = mkt_candidate(f, evs.get(keys.get(r["fid"])), qmin, qmax)
            if c:
                mtips.append((r, c))
        mtips.sort(key=lambda x: x[1]["v"], reverse=True)
    try:
        test_log(tips + mtips)
    except Exception:
        pass
    st.markdown(f'<p class="wr-small">{len(cand)} Spiele geprüft · {n_stats} mit Statistik · {len(nostat)} ohne'
                + (f' (davon {n_mk} mit Live-Pinnacle)' if nostat and ODDS_KEY and st.session_state.get("tip_mkt", True) else "")
                + (f' · Odds-API-Credits übrig: {H(left)}' if left else "") + f' · Stand {berlin_now().strftime("%H:%M")}</p>', unsafe_allow_html=True)
    def mkt_box():
        if mtips:
            st.markdown(f'<div class="wr-h2">📌 {len(mtips)} Markt-Tipp{"s" if len(mtips) != 1 else ""} – Spiele ohne Statistik</div>', unsafe_allow_html=True)
            for r, c in mtips:
                st.markdown(mkt_card(r, c, bank), unsafe_allow_html=True)
                m1, m2 = st.columns(2)
                with m1:
                    if st.button("💾 Speichern", key=f"mkt_save_{r['fid']}_{c['code']}", use_container_width=True):
                        st.toast(f"{c['lab']} @ {de(c['q'])}: {tip_save(r, c, bank)}")
                with m2:
                    if st.button("📊 Spiel öffnen", key=f"mkt_open_{r['fid']}", use_container_width=True):
                        st.session_state["detail_fid"] = r["fid"]
                        st.rerun()
    def warn_box():
        if warn:
            with st.expander(f"⚠️ Verdächtig großer Abstand ({len(warn)}) – nicht genommen"):
                st.markdown("".join(
                    f'<div class="wr-card" style="border:1px solid #E0A800"><b>{H(r["f"]["teams"]["home"]["name"])} {r["gh"]}:{r["ga"]} '
                    f'{H(r["f"]["teams"]["away"]["name"])}</b> <span class="wr-small">{r["minute"]}\'</span><br>{H(c["lab"])} @ {de(c["q"])} · '
                    f'Statistik {de(c["p_st"] * 100, 0)} % vs. Markt {de(c["p_mk"] * 100, 0)} % = <b style="color:#B07800">+{de(c["gap"], 0)} Punkte</b>'
                    '<p class="wr-small" style="margin:4px 0 0">So viel Abstand heißt meist: Der Markt weiß etwas, das die Statistik nicht sieht '
                    '(Verletzung, Rote Karte, Wechsel, Verzögerung).</p></div>' for r, c in warn), unsafe_allow_html=True)
    if not tips:
        warn_box()
        mkt_box()
        if mtips:
            return
        st.markdown('<div class="es"><div class="i">🧘</div><div class="t">Gerade keine Wette</div>'
                    f'<div class="x">In keinem Spiel passen Statistik und eine Quote ab {de(qmin)} zusammen. Warten ist auch eine Entscheidung.</div></div>',
                    unsafe_allow_html=True)
        return
    st.markdown(f'<div class="wr-h2" style="margin-top:4px">🎯 {len(tips)} Tipp{"s" if len(tips) != 1 else ""} – je Spiel 1 Wette</div>', unsafe_allow_html=True)
    for i, (r, c) in enumerate(tips):
        st.markdown(tip_card(r, c, bank, i), unsafe_allow_html=True)
        b1, b2 = st.columns(2)
        with b1:
            if st.button("💾 Speichern", key=f"tip_save_{r['fid']}_{c['code']}", use_container_width=True):
                st.toast(f"{c['lab']} @ {de(c['q'])}: {tip_save(r, c, bank)}")
        with b2:
            if st.button("📊 Spiel öffnen", key=f"tip_open_{r['fid']}", use_container_width=True):
                st.session_state["detail_fid"] = r["fid"]
                st.rerun()
    warn_box()
    mkt_box()
    st.markdown('<p class="wr-small">Pro Spiel wird nur die <b>beste</b> Wette gezeigt. Bedingungen: Quote im gewählten Bereich · Statistik sieht mind. 5 % Value · '
                'Statistik liegt <b>4–12 Punkte über dem Markt</b> (ab 15 Punkten verdächtig – wird nicht genommen). '
                '✅ Stark = Value ab 10 %, 👍 Gut = Value 5–10 %. Spiele ohne Live-Statistik bekommen keinen Tipp. '
                'Keine Garantie – max. 3 Wetten am Tag, Stopp nach 3 Verlusten. Wetten ab 18.</p>', unsafe_allow_html=True)


# ---------------- 📷 Quoten-Screenshot prüfen (KI liest Betano-Screenshot, App rechnet Value) ----------------
SCAN_PROMPT = """Du liest einen Screenshot einer Sportwetten-App (meist Betano, Fußball). Antworte NUR mit JSON, ohne Erklärung:
{"home": "Heimteam", "away": "Gastteam", "minute": Zahl oder null, "score": "1:0" oder null, "bookmaker": "Name oder null",
 "odds": [{"market": "1X2|OU|NG|BTTS|DC", "sel": "...", "line": Zahl oder null, "odd": Dezimalquote, "text": "Originaltext"}]}
Regeln: 1X2: sel = "1" (Heim), "X" (Unentschieden), "2" (Gast). OU = Über/Unter Tore im ganzen Spiel: sel = "O" oder "U", line = z. B. 2.5.
NG = nächstes Tor / Tor Nr. X: sel = "1" (Heim), "0" (kein Tor), "2" (Gast). BTTS = beide treffen: sel = "Y" oder "N".
DC = doppelte Chance: sel = "1X", "X2" oder "12". Halbzeit-, Ecken-, Karten-, Spieler- und Handicap-Märkte weglassen.
Quoten mit Komma als Dezimalzahl mit Punkt schreiben (1,85 -> 1.85). Nur Werte, die wirklich im Bild stehen."""


def _json_from(txt):
    m_ = re.search(r"\{.*\}", txt or "", re.S)
    if not m_:
        raise RuntimeError("Die KI hat keine lesbaren Daten geliefert.")
    return json.loads(m_.group(0))


def vision_extract(img, mime):
    import base64, time
    b64 = base64.b64encode(img).decode("ascii")
    if GEMINI_KEY:
        last = ""
        for mdl in [GEMINI_MODEL] + [x for x in ("gemini-flash-latest", "gemini-flash-lite-latest") if x != GEMINI_MODEL]:
            for attempt in range(2):
                try:
                    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent", timeout=90,
                                      headers={"x-goog-api-key": GEMINI_KEY, "content-type": "application/json"},
                                      json={"contents": [{"role": "user", "parts": [{"text": SCAN_PROMPT}, {"inline_data": {"mime_type": mime, "data": b64}}]}],
                                            "generationConfig": {"responseMimeType": "application/json", "temperature": 0}})
                except requests.RequestException as e:
                    last = str(e)
                    time.sleep(1.5)
                    continue
                if r.status_code in (429, 500, 502, 503, 504):
                    last = f"{mdl}: {r.status_code}"
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if r.status_code == 404:
                    last = f"{mdl}: nicht gefunden"
                    break
                if r.status_code >= 400:
                    raise RuntimeError(f"Gemini-API {r.status_code}: {r.text[:200]}")
                parts = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                return _json_from("".join(p.get("text", "") for p in parts if not p.get("thought")))
        raise RuntimeError(f"Gemini ist gerade überlastet – in 1–2 Minuten noch mal versuchen. [{last}]")
    if CLAUDE_KEY:
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=90,
                          headers={"x-api-key": CLAUDE_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": CLAUDE_MODEL, "max_tokens": 1500, "messages": [{"role": "user", "content": [
                              {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}, {"type": "text", "text": SCAN_PROMPT}]}]})
        if r.status_code >= 400:
            raise RuntimeError(f"Claude-API {r.status_code}: {r.text[:200]}")
        return _json_from("".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text"))
    raise RuntimeError("Kein KI-Key eingetragen (GEMINI_API_KEY in den Streamlit-Secrets – gratis bei Google AI Studio).")


def scan_find_fixture(home, away):
    best, bf = 0, None
    pools = []
    try:
        pools.append(live_fixtures())
    except Exception:
        pass
    for off in (0, 1):
        try:
            pools.append(fixtures_by_date(berlin_today(off)))
        except Exception:
            pass
    for pool in pools:
        for f in pool:
            sh = _name_sim(home or "", f["teams"]["home"]["name"])
            sa = _name_sim(away or "", f["teams"]["away"]["name"])
            if min(sh, sa) >= 0.5 and sh + sa > best:
                best, bf = sh + sa, f
        if bf:
            return bf
    return None


def _scan_label(o, home, away):
    mk, sel, ln = o.get("market"), str(o.get("sel")), o.get("line")
    if mk == "1X2":
        return {"1": f"Sieg {home}", "X": "Unentschieden", "2": f"Sieg {away}"}.get(sel, sel)
    if mk == "OU":
        return ("Über " if sel == "O" else "Unter ") + (de(float(ln), 1) if ln is not None else "?") + " Tore"
    if mk == "NG":
        return {"1": f"Nächstes Tor {home}", "0": "Kein Tor mehr", "2": f"Nächstes Tor {away}"}.get(sel, sel)
    if mk == "BTTS":
        return "Beide treffen: " + ("Ja" if sel == "Y" else "Nein")
    if mk == "DC":
        return f"Doppelte Chance {sel}"
    return o.get("text") or "?"


def _scan_p_live(m, o):
    mk, sel, ln = o.get("market"), str(o.get("sel")), o.get("line")
    if mk == "1X2":
        return p_model(m, "Match Winner", {"1": "home", "X": "draw", "2": "away"}.get(sel, ""), None)
    if mk == "OU" and ln is not None:
        return p_model(m, "Over/Under", "Over" if sel == "O" else "Under", str(ln))
    if mk == "NG":
        return p_model(m, "Next Goal", {"1": "Home", "0": "No Goal", "2": "Away"}.get(sel, ""), None)
    if mk == "BTTS":
        return p_model(m, "Both Teams Score", "Yes" if sel == "Y" else "No", None)
    if mk == "DC":
        return p_model(m, "Double Chance", sel, None)
    return None


def scan_section(bank):
    with st.expander("📷 Quoten-Screenshot prüfen", expanded=False):
        st.markdown('<p class="wr-small" style="margin-top:0">Screenshot vom Spiel bei Betano (oder einem anderen Buchmacher) hochladen – '
                    'die KI liest Spiel und Quoten, die App rechnet Chance, Abstand zum Markt und Value nach deinen Regeln.</p>', unsafe_allow_html=True)
        up = st.file_uploader("Screenshot", type=["png", "jpg", "jpeg", "webp"], key="scan_up", label_visibility="collapsed")
        if not up:
            return
        go = st.button("🔍 Screenshot analysieren", type="primary", use_container_width=True, key="scan_go")
        key = f"scan_{up.name}_{up.size}"
        if go:
            try:
                with st.spinner("KI liest den Screenshot …"):
                    st.session_state[key] = vision_extract(up.getvalue(), up.type or "image/png")
            except Exception as e:
                st.error(str(e))
                return
        data = st.session_state.get(key)
        if not data:
            return
        odds = [o for o in (data.get("odds") or []) if fnum(o.get("odd")) and fnum(o.get("odd")) > 1]
        for o in odds:
            o["odd"] = fnum(o["odd"])
            if o.get("line") is not None:
                o["line"] = fnum(o["line"])
        f = scan_find_fixture(data.get("home"), data.get("away"))
        home = f["teams"]["home"]["name"] if f else (data.get("home") or "Heim")
        away = f["teams"]["away"]["name"] if f else (data.get("away") or "Gast")
        st.markdown(f'<div class="wr-card"><b>Erkannt:</b> {H(data.get("home") or "?")} – {H(data.get("away") or "?")}'
                    f'{" · " + H(str(data.get("score"))) if data.get("score") else ""}{" · " + str(data.get("minute")) + chr(39) if data.get("minute") else ""}'
                    f' · {len(odds)} Quoten{" · " + H(data.get("bookmaker")) if data.get("bookmaker") else ""}<br>'
                    + (f'<span class="wr-small">Zugeordnet: {H(home)} – {H(away)} ({H(f["league"].get("name", ""))})</span>' if f else
                       '<span class="wr-small" style="color:var(--bad)">Spiel nicht in den heutigen/live Spielen gefunden – nur Marge wird gezeigt.</span>')
                    + '</div>', unsafe_allow_html=True)
        if not odds:
            st.warning("Keine passenden Quoten erkannt (nur Sieg, Über/Unter, nächstes Tor, beide treffen, doppelte Chance werden gelesen).")
            return
        # Markt-Chance je Gruppe aus dem Screenshot selbst (ohne Marge)
        grp = {}
        for o in odds:
            grp.setdefault((o["market"], o.get("line")), []).append(o)
        need = {"1X2": 3, "OU": 2, "BTTS": 2, "NG": 2}
        for (mk, ln), lst in grp.items():
            s_ = sum(1 / o["odd"] for o in lst)
            if mk in need and len(lst) >= need[mk] and 0.98 < s_ < 1.35:
                for o in lst:
                    o["p_mk"] = (1 / o["odd"]) / s_
                    o["marge"] = (s_ - 1) * 100
        live = f and f["fixture"]["status"].get("short") in ("1H", "2H", "HT", "ET")
        mode, r = None, None
        if live:
            r = scan_one(f)
            if r.get("has_stats"):
                mode = "Statistik"
                ng_2way = not any(o["market"] == "NG" and str(o["sel"]) == "0" for o in odds)
                for o in odds:
                    p = _scan_p_live(r["m"], o)
                    if p is not None and o["market"] == "NG" and ng_2way and str(o["sel"]) != "0" and (1 - r["m"]["p0"]) > 0.01:
                        p = p / (1 - r["m"]["p0"])
                    o["p"] = p
        elif f:
            try:
                cmp_ = bookie_compare(prematch_odds(f["fixture"]["id"]))
            except Exception:
                cmp_ = {}
            if cmp_:
                mode = "Pinnacle (vor dem Spiel)"
                for o in odds:
                    g = "1X2" if o["market"] == "1X2" else f"OU:{o['line']:g}" if o["market"] == "OU" and o.get("line") is not None else \
                        "BTTS" if o["market"] == "BTTS" else "DC" if o["market"] == "DC" else None
                    sel = {"Y": "Ja", "N": "Nein"}.get(str(o["sel"]), str(o["sel"]))
                    row = next((x for x in (cmp_.get(g) or {}).get("rows", []) if x["sel"] == sel), None) if g else None
                    o["p"] = row["p"] if row else None
        rows, best = "", None
        for o in odds:
            q, p, pm = o["odd"], o.get("p"), o.get("p_mk")
            val = (p * q - 1) * 100 if p else None
            gap = (p - pm) * 100 if (p and pm) else None
            if val is None:
                verdict, col = "–", "var(--mut)"
            elif mode == "Statistik" and gap is not None and gap > GAP_WARN and val > 0:
                verdict, col = "⚠️ verdächtig", "#B07800"
            elif val >= VALUE_MIN and TIP_QMIN <= q <= TIP_QMAX and (mode != "Statistik" or (gap is not None and GAP_MIN <= gap <= GAP_MAX)):
                verdict, col = "✅ Tipp", "var(--good)"
                if best is None or val > best[1]:
                    best = (o, val)
            elif val >= VALUE_MIN:
                verdict, col = "👀 Value, aber Regel nicht erfüllt", "#B07800"
            else:
                verdict, col = "❌ kein Value", "var(--bad)"
            rows += ('<div style="padding:8px 0;border-top:1px solid var(--line)">'
                     f'<div style="display:flex;justify-content:space-between;gap:8px"><b>{H(_scan_label(o, home, away))}</b><b style="font-size:1.1rem">{de(q)}</b></div>'
                     f'<div class="wr-small">Chance {de(p * 100, 0) + " %" if p else "–"} · Markt {de(pm * 100, 0) + " %" if pm else "–"}'
                     f'{" · Abstand " + ("+" if gap >= 0 else "") + de(gap, 0) + " P." if gap is not None else ""} · '
                     f'Value <b style="color:{col}">{(("+" if val >= 0 else "") + de(val, 1) + " %") if val is not None else "–"}</b> · '
                     f'<b style="color:{col}">{verdict}</b></div></div>')
        marg = next((o["marge"] for o in odds if o.get("marge") is not None and o["market"] == "1X2"), None)
        head = (f'<b>Bewertung mit: {H(mode)}</b>' if mode else '<b>Keine eigene Chance berechenbar</b> <span class="wr-small">(Spiel ohne Live-Statistik oder nicht gefunden)</span>')
        if marg is not None:
            head += f' <span class="wr-small">· Marge 1X2 {de(marg, 1)} %</span>'
        tip = (f'<div class="wr-status good" style="margin:8px 0">✅ Beste Wette: <b>{H(_scan_label(best[0], home, away))} @ {de(best[0]["odd"])}</b> · '
               f'Value +{de(best[1], 1)} % · Einsatz {de(bank * 0.02)} €</div>' if best else
               '<div class="wr-status bad" style="margin:8px 0">Keine Wette erfüllt deine Regeln (Quote 1,70–2,50 · Value ≥ 5 % · Abstand 4–12 Punkte).</div>')
        st.markdown(f'<div class="wr-card">{head}{tip}{rows}</div>', unsafe_allow_html=True)
        st.markdown('<p class="wr-small">Die KI kann sich verlesen – Quoten kurz mit dem Screenshot vergleichen. Markt = Chance aus den Quoten im Screenshot ohne Marge.</p>',
                    unsafe_allow_html=True)


def tips_tab(bank):
    scan_section(bank)
    c1, c2 = st.columns(2)
    with c1:
        st.toggle(f"Nur Minute {MIN_FROM}–{MIN_TO}", value=True, key="tip_win")
    with c2:
        auto = st.toggle("Auto alle 2 Min.", value=True, key="tip_auto")
    with st.expander("⚙️ Einstellungen", expanded=False):
        st.slider("Quote von – bis", 1.30, 4.00, (TIP_QMIN, TIP_QMAX), 0.05, key="tip_q")
        st.toggle("Alle Ligen", value=True, key="tip_alle")
        st.toggle("📌 Markt-Tipps für Spiele ohne Statistik (Betano vs. Live-Pinnacle, ca. 2 Credits pro Liga alle 5 Min.)",
                  value=bool(ODDS_KEY), key="tip_mkt", disabled=not ODDS_KEY,
                  help=None if ODDS_KEY else "Braucht ODDS_API_KEY in den Streamlit-Secrets.")
    frag = getattr(st, "fragment", None)
    if auto and frag:
        frag(run_every=120)(tips_body)(bank)
    else:
        tips_body(bank)


def tennis_match(ev):
    """Faire Chance (Pinnacle, sonst Median), beste Quote, Betano-Quote je Spieler."""
    import statistics
    p1, p2 = ev.get("home_team"), ev.get("away_team")
    books = {}
    for bk in ev.get("bookmakers", []):
        mk = next((m for m in bk.get("markets", []) if m.get("key") == "h2h"), None)
        if not mk:
            continue
        pr = {o["name"]: fnum(o.get("price")) for o in mk.get("outcomes", [])}
        if pr.get(p1) and pr.get(p2) and pr[p1] > 1 and pr[p2] > 1:
            books[bk["key"]] = (bk.get("title", bk["key"]), pr[p1], pr[p2])
    if not books:
        return None
    def fair(q1, q2):
        s_ = 1 / q1 + 1 / q2
        return (1 / q1) / s_, (s_ - 1) * 100
    if "pinnacle" in books:
        f1, pin_m = fair(books["pinnacle"][1], books["pinnacle"][2])
        src = "Pinnacle"
    elif len(books) >= 3:
        f1 = statistics.median(fair(b[1], b[2])[0] for b in books.values())
        src, pin_m = f"Median {len(books)} Buchm.", None
    else:
        return None
    try:
        start = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
    except Exception:
        start = None
    live = bool(start and start <= datetime.now(timezone.utc))
    out = {"p1": p1, "p2": p2, "f": {p1: f1, p2: 1 - f1}, "src": src, "live": live, "start": start,
           "tour": ev.get("sport_title", ""), "books": books, "tips": []}
    for name, idx in ((p1, 1), (p2, 2)):
        cand = [(b[idx], k, b) for k, b in books.items() if k != "pinnacle"]
        if not cand:
            continue
        q, key, b = max(cand)
        marg = fair(b[1], b[2])[1]
        p = out["f"][name]
        t = {"markt": f'{"🔴 LIVE · " if live else ""}{p1} – {p2}', "auswahl": f"{name} gewinnt", "q": q, "book": b[0], "margin": marg,
             "p_market": p, "p_model": p, "value": (p * q - 1) * 100, "pin_value": None, "hz": False,
             "betano": next((bb[idx] for kk, bb in books.items() if "betano" in kk), None)}
        t["lvl"], t["why_bad"], t["why_good"] = judge_tennis(t, src)
        out["tips"].append(t)
    return out


def judge_tennis(t, src):
    r, y, g = [], [], []
    q, v = t["q"], t["value"]
    if Q_MIN <= q <= Q_MAX:
        g.append("Quote im Zielbereich")
    elif q < Q_MIN:
        y.append("Quote unter 1,70")
    elif q <= 2.2:
        y.append("Quote über 2,50")
    else:
        r.append("Quote zu hoch für den 60-%-Plan")
    if v > 25:
        r.append(f"Value +{de(v, 0)} % – zu schön, Quote wohl veraltet")
    elif v >= VALUE_MIN:
        g.append(f"Value +{de(v, 1)} % gegen {src}")
    elif v >= 2:
        y.append(f"nur +{de(v, 1)} % gegen {src}")
    else:
        r.append(f"Value {de(v, 1)} % – kein Vorteil")
    if t["margin"] is not None and t["margin"] > MARGE_MAX:
        y.append(f"Marge {de(t['margin'], 1)} % bei {t['book']}")
    if src != "Pinnacle":
        y.append("kein Pinnacle – Vergleich mit Median (schwächer)")
    if t["markt"].startswith("🔴"):
        y.append("Live: Quote kann sich jede Sekunde ändern – in der App prüfen")
    if t.get("betano"):
        bv = (t["p_market"] * t["betano"] - 1) * 100
        (g if bv >= VALUE_MIN else y).append(f"Betano: {de(t['betano'])} ({'+' if bv >= 0 else ''}{de(bv, 1)} % Value)")
    lvl = "no" if r else "small" if y else "go"
    return lvl, r + y, g


def tennis_tab(bank):
    st.markdown('<p class="wr-small">Tennis-Quoten von The Odds API: Pinnacle (Marge rausgerechnet) = faire Chance. '
                'Jeder andere Buchmacher wird dagegen geprüft – Betano extra ausgewiesen.</p>', unsafe_allow_html=True)
    if not ODDS_KEY:
        st.markdown('<div class="wr-card"><b>Für Tennis braucht die App deinen Key von The Odds API.</b>'
                    '<ol style="margin:8px 0 0;padding-left:18px"><li>Key auf the-odds-api.com (Account) kopieren – gratis: 500 Credits/Monat.</li>'
                    '<li>Streamlit → deine App → ⋮ → Settings → Secrets → neue Zeile:<br><code>ODDS_API_KEY = "dein-key"</code> → Save.</li></ol></div>',
                    unsafe_allow_html=True)
        return
    try:
        tours = tennis_tournaments()
    except Exception as e:
        st.error(f"Turniere konnten nicht geladen werden: {e}")
        return
    if not tours:
        st.markdown('<div class="wr-card"><b>Gerade läuft kein Tennis-Turnier mit Quoten.</b><p class="wr-small">In der Winterpause (Mitte Dez.) ist das normal – ab Anfang Januar geht die Saison los.</p></div>',
                    unsafe_allow_html=True)
        return
    names = {t["key"]: t.get("title", t["key"]) for t in tours}
    wahl = st.multiselect("Turniere", list(names), default=list(names)[:4], format_func=lambda k: names[k], key="ten_tours")
    betano = st.toggle("Betano mit abfragen (+1 Credit pro Turnier)", value=True, key="ten_betano")
    nur = st.radio("Spiele", ["Alle", "Nur live", "Nur vor dem Spiel"], horizontal=True, key="ten_nur")
    regions = "eu,de" if betano else "eu"
    cost = len(wahl) * (2 if betano else 1)
    st.markdown(f'<p class="wr-small">Kostet ca. <b>{cost} Credits</b> pro Laden · übrig: {H(st.session_state.get("odds_left", "?"))}</p>', unsafe_allow_html=True)
    if st.button("🎾 Quoten laden", type="primary", use_container_width=True, key="ten_btn", disabled=not wahl):
        matches, err = [], 0
        with st.spinner("Hole Tennis-Quoten …"):
            for k in wahl:
                try:
                    evs, left = tennis_odds(k, regions)
                    st.session_state["odds_left"] = left
                except Exception as e:
                    err += 1
                    st.session_state["ten_err"] = str(e)
                    continue
                for ev in evs:
                    mm = tennis_match(ev)
                    if mm:
                        matches.append(mm)
        st.session_state["ten_res"] = {"matches": matches, "err": err}
    res = st.session_state.get("ten_res")
    if not res:
        return
    ms = res["matches"]
    if nur == "Nur live":
        ms = [m for m in ms if m["live"]]
    elif nur.startswith("Nur vor"):
        ms = [m for m in ms if not m["live"]]
    tips = sorted([t for m in ms for t in m["tips"] if t["lvl"] != "no"], key=lambda t: ({"go": 0, "small": 1}[t["lvl"]], -t["value"]))
    st.markdown(f'<div class="wr-h2">🎾 Value: {sum(1 for t in tips if t["lvl"] == "go")} grün · {sum(1 for t in tips if t["lvl"] == "small")} gelb</div>'
                f'<p class="wr-small">{len(ms)} Matches · {sum(1 for m in ms if m["live"])} live' + (f' · {res["err"]} Fehler: {H(st.session_state.get("ten_err", ""))}' if res["err"] else "") + '</p>'
                + ("".join(tip_card(t, k, bank, f"bei {t['book']}") for k, t in enumerate(tips[:12], 1)) if tips else
                   '<div class="wr-status bad">Kein Value gefunden – die Quoten sind gerade fair. Nicht setzen.</div>'),
                unsafe_allow_html=True)
    if ms:
        rows = ""
        for m in sorted(ms, key=lambda m: (not m["live"], m["start"] or datetime.max.replace(tzinfo=timezone.utc))):
            when = "🔴 live" if m["live"] else (m["start"].astimezone().strftime("%d.%m. %H:%M") if m["start"] else "")
            cells = ""
            for name, idx in ((m["p1"], 1), (m["p2"], 2)):
                best = max(m["books"].values(), key=lambda b: b[idx])
                bet = next((b[idx] for k, b in m["books"].items() if "betano" in k), None)
                cells += (f'<div style="display:flex;justify-content:space-between;gap:6px"><span>{H(name)}</span>'
                          f'<span class="wr-small">fair {de(1 / m["f"][name]) if m["f"][name] > 0.01 else "–"} · beste {de(best[idx])}'
                          + (f' · Betano {de(bet)}' if bet else "") + '</span></div>')
            rows += f'<div style="margin:8px 0"><span class="wr-small">{H(when)} · {H(m["tour"])} · {H(m["src"])}</span>{cells}</div>'
        with st.expander(f"Alle {len(ms)} Matches mit fairen Quoten"):
            st.markdown(rows, unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Faire Quote = Pinnacle ohne Marge. Deine Betano-Quote muss mind. 5 % darüber liegen. Live ohne Spielstand – nach einem Break erst in der App gegenprüfen. Wetten ab 18.</p>',
                unsafe_allow_html=True)


# ---------------- 📅 Vor dem Spiel: Übersicht mit Quoten-Analyse ----------------
def pre_game_summary(item, f):
    """Faire Chancen (Pinnacle/Median) und bester Value für ein Spiel vor dem Anpfiff."""
    tips, has_pin = value_game(item, None)
    pre, src = pick_pre(item.get("bookmakers", []))
    fair = {}
    for grp in (("1", "X", "2"), ("O2.5", "U2.5")):
        qs = {k: pre[k] for k in grp if pre.get(k)}
        if len(qs) == len(grp):
            s_ = sum(1 / q for q in qs.values())
            for k, q in qs.items():
                fair[k] = (1 / q) / s_
    good = sorted([t for t in tips if t["lvl"] != "no" and t["value"] >= 2], key=lambda t: ({"go": 0, "small": 1}[t["lvl"]], -t["value"]))
    return {"f": f, "fair": fair, "src": src, "pin": has_pin, "tips": good, "n_books": len(item.get("bookmakers", []))}


def pre_card(g):
    f, fr = g["f"], g["fair"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    head = (f'<div class="wr-game" style="font-size:1.2rem"><span class="h">{H(home)}</span> – <span class="a">{H(away)}</span></div>'
            f'<div class="wr-meta"><b>{H(f["fixture"]["date"][11:16])} Uhr</b> · {H(f["league"].get("country", ""))} {H(f["league"]["name"])} · {g["n_books"]} Buchmacher</div>')
    lines = ""
    if all(k in fr for k in ("1", "X", "2")):
        fav_k = max(("1", "2"), key=lambda k: fr[k])
        fav = home if fav_k == "1" else away
        p = fr[fav_k]
        txt = (f"<b>{H(fav)}</b> ist klarer Favorit" if p >= 0.6 else f"<b>{H(fav)}</b> ist leichter Favorit" if p >= 0.45 else "Offenes Spiel")
        lines += (f'<div>💪 {txt} · fair 1 {de(fr["1"] * 100, 0)} % / X {de(fr["X"] * 100, 0)} % / 2 {de(fr["2"] * 100, 0)} %</div>'
                  f'<div class="wr-bar" style="margin-top:6px"><i style="width:{fr["1"] * 100:.1f}%;background:var(--h)"></i><i style="width:{fr["X"] * 100:.1f}%;background:var(--line)"></i><i style="width:{fr["2"] * 100:.1f}%;background:var(--a)"></i></div>')
    if "O2.5" in fr:
        o = fr["O2.5"]
        icon, txt = (("🔥", "torreich erwartet") if o >= 0.58 else ("🧊", "torarm erwartet") if o <= 0.45 else ("⚽", "normales Torniveau"))
        lines += f'<div style="margin-top:6px">{icon} {txt} · Über 2,5 fair {de(o * 100, 0)} % (Quote {de(1 / o)})</div>'
    if g["tips"]:
        t = g["tips"][0]
        lines += (f'<div style="margin-top:6px"><span class="wr-amp {t["lvl"]}">{AMP[t["lvl"]]}</span> <b>{H(t["markt"])}: {H(t["auswahl"])} @ {de(t["q"])}</b> '
                  f'bei {H(t["book"])} · Value <b style="color:var(--good)">+{de(t["value"], 1)} %</b></div>')
    else:
        lines += '<div class="wr-small" style="margin-top:6px">Kein Value – Quoten sind fair.</div>'
    lines += f'<div class="wr-small">Faire Quote aus: {H(g["src"] or "–")}</div>'
    return f'<div class="wr-card">{head}<div style="margin-top:8px">{lines}</div></div>'


def pre_overview_tab(bank):
    c1, c2 = st.columns(2)
    with c1:
        tag = st.radio("Tag", ["Heute", "Morgen"], horizontal=True, key="pov_tag", label_visibility="collapsed")
    with c2:
        alle = st.toggle("Alle Ligen", value=False, key="pov_alle")
    flt = st.selectbox("Filter", ["Alle Spiele", "⭐ Nur verfolgte Spiele", "💎 Nur mit Value", "🔥 Torreich (Über 2,5)", "🧊 Torarm (Unter 2,5)", "💪 Klarer Favorit"], key="pov_filter")
    date = berlin_today(0 if tag == "Heute" else 1)
    try:
        fx = fixtures_by_date(date)
    except Exception as e:
        st.error(f"Spielplan konnte nicht geladen werden: {e}")
        return
    fx = [f for f in fx if f["fixture"]["status"].get("short") in ("NS", "TBD") and (alle or f["league"]["id"] in TOP_LIGEN)]
    if not fx:
        st.markdown('<div class="wr-card"><b>Keine offenen Spiele' + (' in den Top-Ligen' if not alle else '') + '.</b>'
                    '<p class="wr-small">„Alle Ligen“ einschalten oder „Morgen“ wählen.</p></div>', unsafe_allow_html=True)
        return
    leagues = {}
    for f in fx:
        leagues.setdefault((f["league"]["id"], f["league"].get("season")), []).append(f)
    if len(leagues) > 25:
        leagues = dict(sorted(leagues.items(), key=lambda kv: -len(kv[1]))[:25])
    ids = {f["fixture"]["id"]: f for fs in leagues.values() for f in fs}
    games, no_odds = [], []
    with st.spinner(f"Hole Vorab-Quoten für {len(ids)} Spiele …"):
        items = {}
        for (lid, season) in leagues:
            try:
                for it in odds_by_league(lid, season, date):
                    items[it["fixture"]["id"]] = it
            except Exception:
                pass
    for fid_, f in ids.items():
        it = items.get(fid_)
        if it and it.get("bookmakers"):
            games.append(pre_game_summary(it, f))
        else:
            no_odds.append(f)
    if flt.startswith("💎"):
        games = [g for g in games if g["tips"]]
    elif flt.startswith("🔥"):
        games = [g for g in games if g["fair"].get("O2.5", 0) >= 0.58]
    elif flt.startswith("🧊"):
        games = [g for g in games if g["fair"].get("U2.5", 0) >= 0.55]
    elif flt.startswith("💪"):
        games = [g for g in games if max(g["fair"].get("1", 0), g["fair"].get("2", 0)) >= 0.6]
    fol = set(store_get()["follow"])
    if flt.startswith("⭐"):
        games = [g for g in games if g["f"]["fixture"]["id"] in fol]
    games.sort(key=lambda g: (g["f"]["fixture"]["id"] not in fol, g["f"]["fixture"]["date"], -(g["tips"][0]["value"] if g["tips"] else -99)))
    st.markdown(f'<p class="wr-small">{len(games)} Spiele mit Quoten · {sum(1 for g in games if g["tips"])} mit Value · '
                f'{sum(1 for g in games if g["tips"] and g["tips"][0]["lvl"] == "go")} grün · API übrig: {H(st.session_state.get("af_left", "?"))}</p>', unsafe_allow_html=True)
    if not games:
        st.markdown('<div class="wr-status bad">Kein Spiel passt zum Filter.</div>', unsafe_allow_html=True)
    for g in games:
        gid_ = g["f"]["fixture"]["id"]
        card = pre_card(g)
        st.markdown(card.replace('<div class="wr-card">', '<div class="wr-card" style="border:2px solid #E0A800">', 1) if gid_ in fol else card, unsafe_allow_html=True)
        c1, c2 = st.columns([1, 3])
        with c1:
            star_button(gid_, f"pov_star_{gid_}", fixture=g["f"])
        with c2:
            if st.button("📊 Spiel öffnen ›", key=f"pov_open_{gid_}", use_container_width=True):
                st.session_state["pre_detail"] = {"f": g["f"], "tag": tag}
                st.rerun()
    if no_odds and flt == "Alle Spiele":
        st.markdown(f'<div class="wr-h2">Noch ohne Quoten ({len(no_odds)})</div><div class="wr-card">' + "".join(
            f'<p style="margin:4px 0"><b>{H(f["fixture"]["date"][11:16])}</b> {H(f["teams"]["home"]["name"])} – {H(f["teams"]["away"]["name"])} '
            f'<span class="wr-small">· {H(f["league"]["name"])}</span></p>' for f in sorted(no_odds, key=lambda f: f["fixture"]["date"])[:40]) + '</div>',
            unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Faire Quote = Pinnacle ohne Marge (sonst Median aller Buchmacher). Value = faire Chance × beste Quote − 1. '
                'Vorab-Wetten zählen zu deinen max. 3 Wetten am Tag. Wetten ab 18.</p>', unsafe_allow_html=True)


def pre_detail_page(bank):
    d = st.session_state.get("pre_detail") or {}
    if st.button("‹ Zurück zur Übersicht", key="pdt_back"):
        st.session_state["pre_detail"] = None
        st.rerun()
    f = d.get("f")
    if not f:
        return
    st.session_state["pre_fid"] = f["fixture"]["id"]
    pre_analysis(f, bank, d.get("tag", ""))
    st.markdown('<div class="wr-h2">🏦 Buchmacher-Vergleich</div>', unsafe_allow_html=True)
    try:
        bookie_block(f, prematch_odds(f["fixture"]["id"]))
    except Exception as e:
        st.warning(f"Buchmacher-Quoten nicht verfügbar: {e}")
    star_button(f["fixture"]["id"], f"pdt_star_{f['fixture']['id']}", fixture=f)
    try:
        books = prematch_odds(f["fixture"]["id"])
        q, _ = pick_pre(books)
        q.update({"HT_" + k: v for k, v in pick_pre_ht(books)[0].items()})
        for bk in books:   # Doppelte Chance + Beide treffen (beste Quote)
            for bet in bk.get("bets", []):
                nm = norm(bet.get("name", ""))
                for v in bet.get("values", []):
                    val, qq = norm(v.get("value", "")), fnum(v.get("odd"))
                    key = ({"home/draw": "DC1X", "draw/away": "DCX2", "home/away": "DC12"}.get(val) if nm == "double chance" else
                           {"yes": "BTTSY", "no": "BTTSN"}.get(val) if nm == "both teams score" else
                           ({"over 1.5": "O1.5", "under 1.5": "U1.5", "over 3.5": "O3.5", "under 3.5": "U3.5"}.get(val) if nm == "goals over/under" else None))
                    if key and qq and qq > q.get(key, 0):
                        q[key] = qq
    except Exception:
        q = {}
    bet_form(f, 0, 0, 0, q, bank, live=False, first_half=True)


# ---------------- 🏦 Buchmacher-Vergleich (Vorab-Quoten aller Buchmacher, beste Quote, Value gegen Pinnacle) ----------------
def _bk_key(name, val):
    """API-Football Markt + Auswahl -> (Gruppe, Auswahl-Code, Text)"""
    n, v = norm(name), norm(str(val))
    if n == "match winner":
        k = {"home": "1", "draw": "X", "away": "2"}.get(v)
        return ("1X2", k) if k else None
    if n == "double chance":
        k = {"home/draw": "1X", "draw/away": "X2", "home/away": "12"}.get(v)
        return ("DC", k) if k else None
    if n == "both teams score":
        k = {"yes": "Ja", "no": "Nein"}.get(v)
        return ("BTTS", k) if k else None
    m_ = re.match(r"^(over|under) (\d+(?:\.\d+)?)$", v)
    if m_ and n in ("goals over/under", "goals over/under first half"):
        ln = m_.group(2)
        if ln not in ("0.5", "1.5", "2.5", "3.5", "4.5"):
            return None
        return (("HTOU:" if "first half" in n else "OU:") + ln, "O" if m_.group(1) == "over" else "U")
    if n == "first half winner":
        k = {"home": "1", "draw": "X", "away": "2"}.get(v)
        return ("HT1X2", k) if k else None
    return None


def bookie_compare(books):
    import statistics
    grp = {}
    for bk in books or []:
        bname = bk.get("name", "?")
        for bet in bk.get("bets", []):
            for v in bet.get("values", []):
                kk = _bk_key(bet.get("name", ""), v.get("value", ""))
                q = fnum(v.get("odd"))
                if kk and q and q > 1:
                    grp.setdefault(kk[0], {}).setdefault(bname, {})[kk[1]] = q
    out = {}
    for g, per_book in grp.items():
        sels = sorted({s_ for d in per_book.values() for s_ in d})
        full = {b: d for b, d in per_book.items() if set(d) == set(sels) and 0.98 < sum(1 / q for q in d.values()) < 1.3}
        fair, src = None, None
        pin = next((d for b, d in full.items() if "pinnacle" in norm(b)), None)
        if pin and len(sels) >= 2:
            s_ = sum(1 / q for q in pin.values())
            fair, src = {k: (1 / q) / s_ for k, q in pin.items()}, "Pinnacle"
        elif len(full) >= 3 and len(sels) >= 2:
            med = {k: statistics.median((1 / d[k]) / sum(1 / q for q in d.values()) for d in full.values()) for k in sels}
            z = sum(med.values())
            fair, src = {k: p / z for k, p in med.items()}, f"Schnitt {len(full)} Buchmacher"
        rows = []
        for k in sels:
            qs = sorted(((d[k], b) for b, d in per_book.items() if k in d), reverse=True)
            if not qs:
                continue
            best_q, best_b = qs[0]
            p = fair.get(k) if fair else None
            rows.append({"sel": k, "best": best_q, "book": best_b, "all": qs, "p": p,
                         "fair": 1 / p if p else None, "value": (p * best_q - 1) * 100 if p else None})
        if rows:
            out[g] = {"rows": rows, "src": src, "n": len(per_book)}
    return out


BK_ORDER = ["1X2", "OU:2.5", "OU:1.5", "OU:3.5", "BTTS", "DC", "HT1X2", "HTOU:0.5", "HTOU:1.5"]


def _bk_label(g, sel, home, away):
    if g in ("1X2", "HT1X2"):
        return ("1. HZ " if g == "HT1X2" else "") + {"1": f"Sieg {home}", "X": "Unentschieden", "2": f"Sieg {away}"}[sel]
    if g == "DC":
        return f"Doppelte Chance {sel}"
    if g == "BTTS":
        return f"Beide treffen: {sel}"
    ln = de(float(g.split(":")[1]), 1)
    return ("1. HZ " if g.startswith("HT") else "") + ("Über " if sel == "O" else "Unter ") + ln


def _bk_title(g):
    return {"1X2": "Sieg / Unentschieden", "BTTS": "Beide treffen", "DC": "Doppelte Chance", "HT1X2": "1. Halbzeit: Sieg"}.get(g) or (
        ("1. Halbzeit: " if g.startswith("HT") else "") + f"Über/Unter {de(float(g.split(':')[1]), 1)} Tore")


def bookie_block(f, books, compact=False):
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    cmp_ = bookie_compare(books)
    if not cmp_:
        st.markdown('<div class="wr-card">Für dieses Spiel gibt es bei API-Football keine Vorab-Quoten mit Buchmacher-Namen.</div>', unsafe_allow_html=True)
        return
    nb = max(v["n"] for v in cmp_.values())
    # Top-Tipps über alle Märkte
    cands = []
    for g, d in cmp_.items():
        for r_ in d["rows"]:
            if r_["value"] is not None:
                cands.append((g, r_))
    plan = [c for c in cands if Q_MIN <= c[1]["best"] <= Q_MAX]
    plan.sort(key=lambda c: (-c[1]["value"], -c[1]["p"]))
    def lvl(r_):
        return "go" if r_["value"] >= VALUE_MIN else "small" if r_["value"] >= 2 else "no"
    top = ""
    good = [c for c in plan if c[1]["value"] >= 0][:3]
    if good:
        for g, r_ in good:
            L = lvl(r_)
            top += (f'<div class="wr-tip {L}"><h4><span class="wr-amp {L}">{"Value" if L == "go" else "knapp" if L == "small" else "kaum Value"}</span>'
                    f'{H(_bk_label(g, r_["sel"], home, away))}</h4>'
                    f'<div class="wr-q">{de(r_["best"])}<small>{H(r_["book"])}</small></div>'
                    f'<div class="wr-chips"><div><span>Chance</span><b>{de(r_["p"] * 100, 0)} %</b></div>'
                    f'<div><span>Faire Quote</span><b>{de(r_["fair"])}</b></div>'
                    f'<div><span>Value</span><b style="color:{"var(--good)" if r_["value"] >= VALUE_MIN else "inherit"}">{"+" if r_["value"] >= 0 else ""}{de(r_["value"], 1)} %</b></div></div></div>')
    else:
        likely = sorted([c for c in cands if Q_MIN <= c[1]["best"] <= Q_MAX], key=lambda c: -c[1]["p"])[:1]
        top = ('<div class="wr-card"><b>Kein Value in deinem Quotenbereich (1,70–2,50).</b> Alle Buchmacher liegen unter der fairen Quote.'
               + (f'<p class="wr-small" style="margin:6px 0 0">Wahrscheinlichster Tipp in deinem Bereich: <b>{H(_bk_label(likely[0][0], likely[0][1]["sel"], home, away))}</b> '
                  f'– beste Quote {de(likely[0][1]["best"])} bei {H(likely[0][1]["book"])} ({de(likely[0][1]["p"] * 100, 0)} %, Value {de(likely[0][1]["value"], 1)} %).</p>' if likely else "")
               + '</div>')
    st.markdown(f'<div class="wr-h2" style="font-size:1.25rem">🏆 Beste Wette nach Value ({nb} Buchmacher verglichen)</div>' + top, unsafe_allow_html=True)
    # Märkte
    for g in [x for x in BK_ORDER if x in cmp_][: (3 if compact else 99)]:
        d = cmp_[g]
        pmax = max((r_["p"] or 0) for r_ in d["rows"])
        body = ""
        for r_ in d["rows"]:
            star = " ⭐" if r_["p"] and r_["p"] == pmax else ""
            vtxt = (("+" if r_["value"] >= 0 else "") + de(r_["value"], 1) + " %") if r_["value"] is not None else "–"
            vcol = "var(--mut)" if r_["value"] is None or not (Q_MIN <= r_["best"] <= Q_MAX) else "var(--good)" if r_["value"] >= VALUE_MIN else "var(--bad)" if r_["value"] < 0 else "inherit"
            others = " · ".join((f'<b style="color:#8A6A00">{H(b)} {de(q)}</b>' if "pinnacle" in norm(b) else f'{H(b)} {de(q)}') for q, b in r_["all"][1:6])
            body += ('<div style="padding:8px 0;border-top:1px solid var(--line)">'
                     f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline"><b>{H(_bk_label(g, r_["sel"], home, away))}{star}</b>'
                     f'<span style="white-space:nowrap"><b style="font-size:1.15rem;color:var(--good)">{de(r_["best"])}</b> <span class="wr-small">{H(r_["book"])}</span></span></div>'
                     f'<div class="wr-small">Chance <b>{de(r_["p"] * 100, 0) + " %" if r_["p"] else "–"}</b> · faire Quote {de(r_["fair"]) if r_["fair"] else "–"} · '
                     f'Value <b style="color:{vcol}">{vtxt}</b></div>'
                     + (f'<div class="wr-small" style="opacity:.85">Andere: {others}</div>' if others else "") + '</div>')
        st.markdown(f'<div class="wr-card"><b>{H(_bk_title(g))}</b> <span class="wr-small">· faire Quote aus {H(d["src"] or "– (zu wenig Buchmacher)")}</span>{body}</div>',
                    unsafe_allow_html=True)
    st.markdown('<p class="wr-small">Grün = beste Quote mit Buchmacher · ⭐ = wahrscheinlichster Ausgang im Markt · Chance/faire Quote = Pinnacle ohne Marge '
                '(sonst Schnitt aller Buchmacher) · Value = Chance × beste Quote − 1. Betano/Tipico sind bei API-Football meist nicht dabei – '
                'dort vor dem Setzen kurz vergleichen. Quoten vor dem Spiel, alle 15 Min. aktualisiert.</p>', unsafe_allow_html=True)


# ---------------- ⏱️ 1. Halbzeit: Vorab-Quote vs. Live-Quote ----------------
HT_LAB = {"H1": "HZ 1 (Heim)", "HX": "HZ X", "H2": "HZ 2 (Auswärts)", "HO0.5": "HZ Über 0,5", "HU0.5": "HZ Unter 0,5",
          "HO1.5": "HZ Über 1,5", "HU1.5": "HZ Unter 1,5"}


def _ht_key(plain, val, hcap):
    v = norm(val)
    if plain == "Match Winner":
        return {"home": "H1", "1": "H1", "draw": "HX", "x": "HX", "away": "H2", "2": "H2"}.get(v)
    if plain == "Over/Under":
        m_ = re.match(r"(over|under)\s*([\d.]+)?", v)
        if not m_:
            return None
        line = fnum(m_.group(2)) if m_.group(2) else fnum(hcap)
        if line in (0.5, 1.5):
            return ("HO" if m_.group(1) == "over" else "HU") + ("0.5" if line == 0.5 else "1.5")
    return None


def pick_pre_ht(books):
    import statistics
    per, pin = {}, {}
    for bk in books or []:
        is_pin = "pinnacle" in norm(bk.get("name", ""))
        for bet in bk.get("bets", []):
            name = bet.get("name", "")
            if not is_ht(name):
                continue
            plain = ht_plain(name)
            for v in bet.get("values", []):
                q = fnum(v.get("odd"))
                k = _ht_key(plain, v.get("value", ""), v.get("handicap")) if q else None
                if k:
                    per.setdefault(k, []).append(q)
                    if is_pin:
                        pin[k] = q
    out = {k: statistics.median(v) for k, v in per.items()}
    out.update(pin)
    return out, ("Pinnacle" if pin else (f"Schnitt von Buchmachern" if per else ""))


def pick_live_ht(od):
    out = {}
    for bet in (od[0].get("odds", []) if od else []):
        name = bet.get("name", "")
        if not is_ht(name):
            continue
        plain = ht_plain(name)
        for v in bet.get("values", []):
            if v.get("suspended"):
                continue
            q = fnum(v.get("odd"))
            k = _ht_key(plain, v.get("value", ""), v.get("handicap")) if q else None
            if k and k not in out:
                out[k] = q
    return out


def ht_pre_vs_live_block(r):
    f, mh = r["f"], r["mh"]
    fid, minute = r["fid"], r["minute"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    try:
        pre, src = pick_pre_ht(prematch_odds(fid))
    except Exception:
        pre, src = {}, ""
    try:
        lv = pick_live_ht(live_odds(fid))
    except Exception:
        lv = {}
    if not pre and not lv:
        st.markdown('<div class="wr-status bad">Für die 1. Halbzeit gibt es bei diesem Spiel keine Quoten.</div>', unsafe_allow_html=True)
        return
    pm = {"H1": mh["o"]["pH"], "HX": mh["o"]["pD"], "H2": mh["o"]["pA"],
          "HO0.5": p_model(mh, "Over/Under", "Over", "0.5"), "HU0.5": p_model(mh, "Over/Under", "Under", "0.5"),
          "HO1.5": p_model(mh, "Over/Under", "Over", "1.5"), "HU1.5": p_model(mh, "Over/Under", "Under", "1.5")}
    pmk = {}
    for grp in (("H1", "HX", "H2"), ("HO0.5", "HU0.5"), ("HO1.5", "HU1.5")):
        qs = {k: lv[k] for k in grp if lv.get(k)}
        if len(qs) == len(grp):
            s_ = sum(1 / q for q in qs.values())
            if 0.98 < s_ < 1.35:
                for k, q in qs.items():
                    pmk[k] = (1 / q) / s_
    for k, q in lv.items():
        update_range(fid, "HZ" + k, q, minute)
    rng = odds_range_store().get(fid, {})
    labels = dict(HT_LAB, H1=f"HZ Sieg {home}", H2=f"HZ Sieg {away}")
    rows, fits = "", []
    for k in ("H1", "HX", "H2", "HO0.5", "HU0.5", "HO1.5", "HU1.5"):
        a, b, p = pre.get(k), lv.get(k), pm.get(k)
        if a is None and b is None:
            continue
        if p is not None and (p > 0.995 or p < 0.005):
            p = None   # schon entschieden (z. B. HZ Über 0,5 nach einem Tor)
        val = (p * b - 1) * 100 if p is not None and b else None
        out_plan = b is not None and not (Q_MIN <= b <= Q_MAX)
        col = ("var(--mut)" if out_plan else "var(--good)" if val is not None and val >= VALUE_MIN
               else "var(--bad)" if val is not None and val < 0 else "inherit")
        ch = (b / a - 1) * 100 if a and b else None
        ch_txt = (("▲ +" if ch > 0 else "▼ ") + de(ch, 0) + " %") if ch is not None and abs(ch) >= 1 else ""
        mm = ""
        if "HZ" + k in rng:
            (lo_, lm), (hi_, hm) = rng["HZ" + k]
            mm = f'Tief <b style="color:var(--bad)">{de(lo_)}</b> {lm}\' · Hoch <b style="color:var(--good)">{de(hi_)}</b> {hm}\''
        ptxt = ""
        if p is not None and k in pmk:
            d = (p - pmk[k]) * 100
            fits.append((k, d, p, b, val))
            ptxt = (f'<span style="color:var(--good)">✅ passt</span>' if abs(d) <= 5 else
                    f'<span style="color:#B07800">⚠️ Statistik +{de(d, 0)} – verdächtig</span>' if d > GAP_WARN else
                    f'<span style="color:var(--h)">📈 Statistik +{de(d, 0)}</span>' if d > 5 else
                    f'<span style="color:var(--bad)">📉 Markt +{de(-d, 0)}</span>') + f' (Markt {de(pmk[k] * 100, 0)} %)'
        val_txt = (("+" if val >= 0 else "") + de(val, 0) + " %") if val is not None else "–"
        rows += ('<div style="padding:8px 0;border-top:1px solid var(--line)">'
                 f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">'
                 f'<b>{H(labels[k])}</b><span style="white-space:nowrap"><b style="font-size:1.15rem">{de(b) if b else "–"}</b>'
                 f'<span class="wr-small"> live</span> · Value <b style="color:{col}">{val_txt}</b></span></div>'
                 f'<div class="wr-small">Vorab {de(a) if a else "–"}' + (f' → {ch_txt}' if ch_txt else "") + (f' · {mm}' if mm else "") + '</div>'
                 f'<div class="wr-small">Statistik <b>{de(p * 100, 0) + " %" if p is not None else "entschieden"}</b>' + (f' · {ptxt}' if ptxt else "") +
                 (' · <i>Quote außerhalb deines Plans</i>' if out_plan else "") + '</div></div>')
    who = dict(labels)
    if 20 <= minute <= 41:
        regel = "🟢 1.-HZ-Fenster offen (Minute 20–41)"
    elif minute >= 42:
        regel = "🔴 Ab Minute 42 keine 1.-HZ-Wette mehr"
    else:
        regel = f"🟡 1.-HZ-Wetten erst ab Minute 20 (noch {20 - minute} Min.)"
    st.markdown('<div class="wr-card" style="margin-top:-6px">'
                f'<b>Tor bis zur Pause: {de((1 - mh["p0"]) * 100, 0)} %</b> · <span class="wr-small">{H(regel)}</span>'
                f'<div style="margin-top:6px">{rows}</div>'
                + fit_summary(fits, who, minute, (20, 41))
                + f'<p class="wr-small" style="margin:6px 0 0">Vorab = letzter Stand vor Anpfiff ({H(src) or "keine Daten"}) · Statistik = Chance bis zur Pause laut Live-Daten · '
                  'Value grau = Quote außerhalb 1,70–2,50.</p></div>', unsafe_allow_html=True)


# ---------------- ✅ Passt: Statistik und Quote einig – Tor kommt / kein Tor mehr ----------------
def goal_line_odds(od, goals_now):
    """Über/Unter (Stand + 0,5) live: Quote auf 'noch ein Tor' und 'kein Tor mehr'."""
    want = goals_now + 0.5
    for bet in (od[0].get("odds", []) if od else []):
        name = norm(bet.get("name", ""))
        if not re.search(r"^(over/under line|over/under|match goals|goals over/under)$", name):
            continue
        ov = un = None
        for v in bet.get("values", []):
            if v.get("suspended"):
                continue
            val, q = norm(v.get("value", "")), fnum(v.get("odd"))
            m_ = re.match(r"(over|under)\s*([\d.]+)?", val)
            if not m_ or not q:
                continue
            line = fnum(m_.group(2)) if m_.group(2) else fnum(v.get("handicap"))
            if line == want:
                if m_.group(1) == "over":
                    ov = q
                else:
                    un = q
        if ov and un:
            return ov, un
    return None, None


def fit_game(f):
    r = scan_one(f)
    if not r["has_stats"]:
        return None
    od = live_odds(r["fid"])
    if not od:
        return None
    g = r["gh"] + r["ga"]
    ov, un = goal_line_odds(od, g)
    lv = pick_live_main(od, g)
    p_mod = 1 - r["p0"]
    p_mkt, src = None, ""
    if ov and un:
        s_ = 1 / ov + 1 / un
        p_mkt, src = (1 / ov) / s_, f"Über/Unter {de(g + 0.5, 1)}"
    elif lv.get("NG0") and lv.get("NG1") and lv.get("NG2"):
        s_ = sum(1 / lv[k] for k in ("NG1", "NG0", "NG2"))
        p_mkt, src = 1 - (1 / lv["NG0"]) / s_, "Nächstes Tor"
    if p_mkt is None:
        return None
    d = (p_mod - p_mkt) * 100
    r.update(ov=ov, un=un, lv=lv, p_mod=p_mod, p_mkt=p_mkt, d=d, src=src)
    if abs(d) <= 6 and p_mod >= 0.6 and p_mkt >= 0.6:
        r["kind"] = "tor"
    elif abs(d) <= 6 and p_mod <= 0.4 and p_mkt <= 0.4:
        r["kind"] = "kein"
    else:
        r["kind"] = "offen"
    return r


def fit_card(r, bank):
    f = r["f"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    g, minute = r["gh"] + r["ga"], r["minute"]
    tor = r["kind"] == "tor"
    p = r["p_mod"] if tor else 1 - r["p_mod"]
    pm = r["p_mkt"] if tor else 1 - r["p_mkt"]
    q = r["ov"] if tor else r["un"]
    bet = f'Über {de(g + 0.5, 1)} (noch ein Tor)' if tor else f'Unter {de(g + 0.5, 1)} (kein Tor mehr)'
    if q is None and not tor and r["lv"].get("NG0"):
        q, bet = r["lv"]["NG0"], "Nächstes Tor: Kein Tor"
    val = (p * q - 1) * 100 if q else None
    in_plan = q is not None and Q_MIN <= q <= Q_MAX
    in_win = MIN_FROM <= minute <= MIN_TO
    ok = in_plan and in_win and val is not None
    lvl = "go" if ok and val >= VALUE_MIN else "small" if ok and val >= 0 else "no"
    tag = "⚽ Tor kommt" if tor else "🧊 Kein Tor mehr"
    extra = ""
    if tor:
        lam = r["m"]["lam"] or 1
        nh, na = r["nh"] / max(r["p1"], 1e-6), r["na"] / max(r["p1"], 1e-6)
        fav = home if nh >= na else away
        extra = f'<div class="wr-small">Wenn ein Tor fällt, eher durch <b>{H(fav)}</b> ({de(max(nh, na) * 100, 0)} %)</div>'
    why = []
    why.append(f"Statistik {de(p * 100, 0)} % · Buchmacher {de(pm * 100, 0)} % → Unterschied {de(abs(r['d']), 0)} Punkte (✅ passt)")
    if q:
        why.append(f"Mindestquote {de(1.05 / p)} · Value {'+' if (val or 0) >= 0 else ''}{de(val or 0, 0)} %")
    if not in_win:
        why.append(f"Minute {minute}: außerhalb 55–80" + (" – ab 85 nicht mehr setzen" if minute >= MIN_STOP else ""))
    if q and not in_plan:
        why.append("Quote außerhalb 1,70–2,50")
    if val is not None and val < 0:
        why.append("Richtung stimmt, aber die Quote ist fair bis knapp – die Marge frisst den Vorteil. Nur setzen, wenn deine Quote über der Mindestquote liegt.")
    stake = de(bank_stake(lvl, bank)) + " €" if lvl != "no" else "–"
    li = "".join(f'<li class="{"g" if k == 0 else "y"}">{H(x)}</li>' for k, x in enumerate(why))
    return (f'<div class="wr-tip {lvl}"><h4><span class="wr-amp {lvl}">{tag}</span>{H(home)} <b>{r["gh"]}:{r["ga"]}</b> {H(away)} · {minute}\'</h4>'
            f'<div class="wr-q">{de(q) if q else "–"}<small>{H(bet)}</small></div>'
            '<div class="wr-chips">'
            f'<div><span>Statistik</span><b>{de(p * 100, 0)} %</b></div>'
            f'<div><span>Buchmacher</span><b>{de(pm * 100, 0)} %</b></div>'
            f'<div><span>Einsatz</span><b>{stake}</b></div></div>'
            + extra + f'<ul>{li}</ul></div>')


def fit_body(bank):
    try:
        fx = live_fixtures()
    except Exception as e:
        st.error(f"Live-Spiele konnten nicht geladen werden: {e}")
        return
    alle = st.session_state.get("fit_alle", False)
    fen = st.session_state.get("fit_fenster", "Minute 55–80")
    lo, hi = (MIN_FROM, MIN_TO) if fen.startswith("Minute 55") else (0, 130)
    cand = [f for f in fx if (alle or f["league"].get("id") in TOP_LIGEN) and lo <= int(f["fixture"]["status"].get("elapsed") or 0) <= hi
            and f["fixture"]["status"].get("short") not in ("HT", "BT", "P")]
    cand = sorted(cand, key=lambda f: f["league"].get("id") not in TOP_LIGEN)[:20]
    if not cand:
        st.markdown(f'<div class="wr-card"><b>Gerade kein passendes Live-Spiel</b> ({len(fx)} weltweit live).'
                    '<p class="wr-small">„Alle Ligen“ oder „Alle Minuten“ wählen.</p></div>', unsafe_allow_html=True)
        return
    res = []
    with st.spinner(f"Vergleiche Statistik und Quote in {len(cand)} Spielen …"):
        for f in cand:
            try:
                g = fit_game(f)
                if g:
                    res.append(g)
            except Exception:
                pass
    flt = st.session_state.get("fit_filter", "Beides")
    tor = sorted([r for r in res if r["kind"] == "tor"], key=lambda r: -min(r["p_mod"], r["p_mkt"]))
    kein = sorted([r for r in res if r["kind"] == "kein"], key=lambda r: max(r["p_mod"], r["p_mkt"]))
    st.markdown(f'<p class="wr-small">{len(cand)} Spiele geprüft · {len(res)} mit Statistik & Quote · ca. {2 * len(cand)} Abfragen · '
                f'übrig: {H(st.session_state.get("af_left", "?"))}</p>', unsafe_allow_html=True)
    if flt in ("Beides", "⚽ Tor kommt"):
        st.markdown(f'<div class="wr-h2">⚽ Tor kommt – Statistik & Quote einig ({len(tor)})</div>'
                    + ("".join(fit_card(r, bank) for r in tor) if tor else '<div class="wr-status bad">Gerade kein Spiel, in dem beide klar ein Tor erwarten.</div>'),
                    unsafe_allow_html=True)
    if flt in ("Beides", "🧊 Kein Tor mehr"):
        st.markdown(f'<div class="wr-h2">🧊 Kein Tor mehr – Statistik & Quote einig ({len(kein)})</div>'
                    + ("".join(fit_card(r, bank) for r in kein) if kein else '<div class="wr-status bad">Gerade kein Spiel, in dem beide klar kein Tor mehr erwarten.</div>'),
                    unsafe_allow_html=True)
    rest = [r for r in res if r["kind"] == "offen"]
    if rest:
        with st.expander(f"Nicht einig oder unklar ({len(rest)})"):
            st.markdown("".join(
                f'<p style="margin:6px 0">{r["minute"]}\' {H(r["f"]["teams"]["home"]["name"])} {r["gh"]}:{r["ga"]} {H(r["f"]["teams"]["away"]["name"])}<br>'
                f'<span class="wr-small">Noch ein Tor: Statistik {de(r["p_mod"] * 100, 0)} % · Buchmacher {de(r["p_mkt"] * 100, 0)} % '
                f'({"einig, aber nicht klar" if abs(r["d"]) <= 6 else "Unterschied " + de(abs(r["d"]), 0) + " Punkte"})</span></p>' for r in rest),
                unsafe_allow_html=True)
    st.markdown('<p class="wr-small">„Passt“ = Statistik und Buchmacher liegen höchstens 6 Punkte auseinander und beide sind klar (ab 60 %). '
                'Das ist die sicherere Richtung – Value gibt es meist nur wenig. Quote vor dem Setzen in deiner App prüfen. Wetten ab 18.</p>', unsafe_allow_html=True)


def fit_tab(bank):
    c1, c2 = st.columns(2)
    with c1:
        st.toggle("Alle Ligen", value=False, key="fit_alle")
    with c2:
        auto = st.toggle("Auto alle 3 Min.", value=True, key="fit_auto")
    st.radio("Zeitfenster", ["Minute 55–80 (deine Regel)", "Alle Minuten"], horizontal=True, key="fit_fenster")
    st.radio("Anzeigen", ["Beides", "⚽ Tor kommt", "🧊 Kein Tor mehr"], horizontal=True, key="fit_filter")
    frag = getattr(st, "fragment", None)
    if auto and frag:
        frag(run_every=180)(fit_body)(bank)
    elif st.button("✅ Jetzt prüfen", type="primary", use_container_width=True, key="fit_btn"):
        fit_body(bank)


# ---------------- 📈 Spielverlauf (eigene Druck-Kurve aus der Live-Statistik) ----------------
def _intensity(d):
    xg = d.get("xg") or 0
    return 1.0 * d.get("shots", 0) + 1.5 * d.get("sot", 0) + 0.5 * d.get("box", 0) + 0.4 * d.get("cor", 0) + 4.0 * xg


def flow_series(fid):
    """[(von, bis, wert, geschätzt)] – wert > 0 = Heim drückt, < 0 = Gast drückt."""
    hist = sorted(snap_store().get(fid, []), key=lambda h: h[0])
    out = []
    if not hist:
        return out
    m0, s0 = hist[0]
    if m0 >= 3:   # alles vor dem ersten Abruf: nur Durchschnitt bekannt
        out.append((0, m0, (_intensity(s0["home"]) - _intensity(s0["away"])) / m0, True))
    for (ma, sa), (mb, sb) in zip(hist, hist[1:]):
        if mb <= ma:
            continue
        dh = {k: max(0, (sb["home"][k] or 0) - (sa["home"][k] or 0)) for k in sb["home"]}
        da = {k: max(0, (sb["away"][k] or 0) - (sa["away"][k] or 0)) for k in sb["away"]}
        out.append((ma, mb, (_intensity(dh) - _intensity(da)) / (mb - ma), False))
    return out


TYP_INT90 = 59.0   # typische Intensität pro 90 Min. (Schüsse, Schüsse aufs Tor, Strafraum, Ecken, xG gewichtet)


def pressure_html(r):
    """Wer macht wie viel Druck – gesamt und in den letzten Minuten – und wie intensiv ist das Spiel?"""
    f, fid, minute = r["f"], r["fid"], r["minute"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    snap = _snap(r["S"])
    ih, ia = _intensity({k: (v or 0) for k, v in snap["home"].items()}), _intensity({k: (v or 0) for k, v in snap["away"].items()})
    if ih + ia <= 0 or minute < 5:
        return ""
    def bar(label, h, a):
        sh = h / (h + a) if h + a > 0 else 0.5
        who = home if sh >= 0.5 else away
        word = ("klar mehr Druck" if max(sh, 1 - sh) >= 0.65 else "etwas mehr Druck" if max(sh, 1 - sh) >= 0.55 else None)
        txt = f"<b>{H(who)}</b> macht {word}" if word else "ausgeglichen"
        return (f'<div style="margin-top:6px"><div class="wr-small" style="display:flex;justify-content:space-between">'
                f'<span>{label}: {txt}</span><span><b style="color:#2E9E5B">{de(sh * 100, 0)} %</b> : <b style="color:#4361EE">{de((1 - sh) * 100, 0)} %</b></span></div>'
                f'<div class="wr-bar" style="margin-top:3px"><i style="width:{sh * 100:.1f}%;background:#2E9E5B"></i><i style="width:{(1 - sh) * 100:.1f}%;background:#4361EE"></i></div></div>')
    out = bar("Druck gesamt", ih, ia)
    hist = sorted(snap_store().get(fid, []), key=lambda h_: h_[0])
    old = [h_ for h_ in hist if 6 <= minute - h_[0] <= 20]
    rec_level = None
    if old:
        m0, s0 = old[0]
        dh = {k: max(0, (snap["home"][k] or 0) - (s0["home"][k] or 0)) for k in snap["home"]}
        da = {k: max(0, (snap["away"][k] or 0) - (s0["away"][k] or 0)) for k in snap["away"]}
        rh, ra = _intensity(dh), _intensity(da)
        win = minute - m0
        if rh + ra > 0:
            out += bar(f"Letzte {win} Min.", rh, ra)
        rec_level = (rh + ra) / win * 90 / TYP_INT90
    lvl = (ih + ia) / minute * 90 / TYP_INT90
    def word(x):
        return ("🔥 sehr hoch" if x >= 1.3 else "⚡ hoch" if x >= 1.08 else "➖ normal" if x >= 0.8 else "🧊 niedrig")
    inten = f'Druck im Spiel: <b>{word(lvl)}</b> ({de(lvl, 1)}× normal)'
    if rec_level is not None:
        trend = "steigt" if rec_level > lvl * 1.15 else "fällt" if rec_level < lvl * 0.85 else "gleich"
        inten += f' · zuletzt <b>{word(rec_level)}</b> ({de(rec_level, 1)}×, {trend})'
    return f'<div style="margin-top:8px"><div class="wr-small">{inten}</div>{out}</div>'


def chances_defense_html(r):
    """Wer hat die gefährlicheren Chancen, wer verteidigt besser (Chancen-Qualität, Strafraum, Torwart)?"""
    f, S, minute = r["f"], r["S"], r["minute"]
    if minute < 10:
        return ""
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    g = lambda side, k: float(S[side].get(k) or 0)
    t = {}
    for side in ("home", "away"):
        shots, sot, box = g(side, "Total Shots"), g(side, "Shots on Goal"), g(side, "Shots insidebox")
        xg = S[side].get("expected_goals")
        danger = (xg if xg is not None else 0.11 * sot + 0.04 * box) + 0.06 * sot + 0.02 * box
        t[side] = {"shots": shots, "sot": sot, "box": box, "xg": xg, "danger": danger, "saves": g(side, "Goalkeeper Saves")}
    if t["home"]["shots"] + t["away"]["shots"] < 3:
        return ""
    gh, ga = r["gh"], r["ga"]
    conceded = {"home": ga, "away": gh}
    def def_score(side):
        opp = t["away" if side == "home" else "home"]
        xgps = (opp["xg"] / opp["shots"]) if (opp["xg"] is not None and opp["shots"]) else (0.1 if opp["shots"] else 0.0)
        box_share = opp["box"] / opp["shots"] if opp["shots"] else 0.0
        faced = t[side]["saves"] + conceded[side]
        save_rate = t[side]["saves"] / faced if faced else 1.0
        per90 = opp["danger"] / minute * 90
        return (0.35 * max(0, 1 - xgps / 0.25) + 0.2 * (1 - box_share) + 0.2 * save_rate + 0.25 * max(0, 1 - per90 / 3.0)), xgps, save_rate, faced
    def bar(label, h, a, good_txt):
        sh = h / (h + a) if h + a > 0 else 0.5
        who = home if sh >= 0.5 else away
        word = ("klar" if max(sh, 1 - sh) >= 0.65 else "etwas" if max(sh, 1 - sh) >= 0.55 else None)
        txt = f"<b>{H(who)}</b> {word} {good_txt}" if word else "ausgeglichen"
        return (f'<div style="margin-top:6px"><div class="wr-small" style="display:flex;justify-content:space-between">'
                f'<span>{label}: {txt}</span><span><b style="color:#2E9E5B">{de(sh * 100, 0)} %</b> : <b style="color:#4361EE">{de((1 - sh) * 100, 0)} %</b></span></div>'
                f'<div class="wr-bar" style="margin-top:3px"><i style="width:{sh * 100:.1f}%;background:#2E9E5B"></i><i style="width:{(1 - sh) * 100:.1f}%;background:#4361EE"></i></div></div>')
    out = bar("🎯 Große Chancen", t["home"]["danger"], t["away"]["danger"], "gefährlicher")
    dh, xh, sh_, fh = def_score("home")
    da, xa, sa_, fa = def_score("away")
    out += bar("🛡️ Abwehr", dh, da, "stabiler")
    def line(side, name):
        x = t[side]
        q = f'xG {de(x["xg"])} aus {int(x["shots"])} Schüssen ({de(x["xg"] / x["shots"], 2)} pro Schuss)' if (x["xg"] is not None and x["shots"]) else f'{int(x["shots"])} Schüsse'
        return f'{H(name)}: {q}, {int(x["box"])} im Strafraum, {int(x["sot"])} aufs Tor'
    gk = []
    for side, name, faced in (("home", home, fh), ("away", away, fa)):
        if faced:
            gk.append(f'Torwart {H(name)}: {int(t[side]["saves"])} von {int(faced)} gehalten')
    return ('<div style="margin-top:8px">' + out +
            f'<div class="wr-small" style="margin-top:4px">{line("home", home)}<br>{line("away", away)}'
            + (f'<br>{" · ".join(gk)}' if gk else "") + '</div></div>')


def flow_svg(r):
    f = r["f"]
    fid, minute = r["fid"], r["minute"]
    ser = flow_series(fid)
    W, Hh, mid = 300, 64, 32
    end = max(95, minute + 2)
    x = lambda mn: mn / end * W
    scale = max([abs(v) for _, _, v, _ in ser] + [0.15])
    bars = ""
    for a, b, v, est in ser:
        h = min(abs(v) / scale, 1) * (mid - 6)
        if h < 0.5:
            continue
        col = "#2E9E5B" if v > 0 else "#4361EE"
        y = mid - h if v > 0 else mid
        bars += (f'<rect x="{x(a):.1f}" y="{y:.1f}" width="{max(x(b) - x(a) - 0.6, 0.8):.1f}" height="{h:.1f}" '
                 f'fill="{col}" opacity="{0.35 if est else 0.85}"/>')
    hid = f["teams"]["home"]["id"]
    marks = ""
    for e in f.get("events") or []:
        t = e.get("type")
        if t not in ("Goal", "Card"):
            continue
        if t == "Card" and "red" not in norm(e.get("detail", "")):
            continue
        if t == "Goal" and "missed" in norm(e.get("detail", "")):
            continue
        mn = ((e.get("time") or {}).get("elapsed") or 0) + 0
        home_ev = (e.get("team") or {}).get("id") == hid
        y = 7 if home_ev else Hh - 3
        sym = "⚽" if t == "Goal" else "🟥"
        marks += f'<text x="{x(mn):.1f}" y="{y}" font-size="9" text-anchor="middle">{sym}</text>'
    gap = f'<rect x="{x(minute):.1f}" y="0" width="{max(W - x(minute), 0):.1f}" height="{Hh}" fill="#00000010"/>'
    svg = (f'<svg viewBox="0 0 {W} {Hh}" width="100%" height="{Hh}" preserveAspectRatio="none" style="display:block">'
           f'<rect x="0" y="0" width="{W}" height="{mid}" fill="#2E9E5B14"/><rect x="0" y="{mid}" width="{W}" height="{mid}" fill="#4361EE14"/>'
           f'{bars}{gap}'
           f'<line x1="{x(45):.1f}" y1="2" x2="{x(45):.1f}" y2="{Hh - 2}" stroke="#ffffff" stroke-width="2"/>'
           f'<line x1="0" y1="{mid}" x2="{W}" y2="{mid}" stroke="#00000030" stroke-width="0.6"/>'
           f'<line x1="{x(minute):.1f}" y1="0" x2="{x(minute):.1f}" y2="{Hh}" stroke="#C2412D" stroke-width="1.4"/>'
           f'{marks}</svg>')
    known = [s_ for s_ in ser if not s_[3]]
    note = ("noch wenig Messpunkte – helle Balken = Durchschnitt vor dem ersten Abruf" if len(known) < 3
            else f"{len(known)} Messpunkte")
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    return (f'<div style="margin-top:8px"><div class="wr-small" style="display:flex;justify-content:space-between">'
            f'<span style="color:#2E9E5B">▲ {H(home)}</span><b>Spielverlauf</b><span style="color:#4361EE">▼ {H(away)}</span></div>'
            f'{svg}<div class="wr-small">{H(note)}</div></div>')


# ---------------- 📈 Tor-Gefahr-Kurve (pro Team, wie in Live-Apps) ----------------
TEAM_RATE90 = 1.35   # typische Tore pro Team und Spiel


def _p10(int_per90):
    """Intensität eines Teams pro 90 Min. -> Chance auf ein Tor in den nächsten 10 Min."""
    r = min(max(int_per90 / (TYP_INT90 / 2), 0), 4.5)
    return 1 - math.exp(-TEAM_RATE90 / 90 * 10 * r)


def _isnap(d):
    return _intensity({k: (v or 0) for k, v in d.items()})


def threat_series(fid):
    """[(minute, p_heim, p_gast, geschätzt)] – Tor-Gefahr der nächsten 10 Min. aus den letzten ~6–10 Minuten."""
    hist = sorted(snap_store().get(fid, []), key=lambda h: h[0])
    out = []
    zero = {k: 0 for k in ("xg", "sot", "shots", "box", "cor")}
    for i, (mb, sb) in enumerate(hist):
        if mb <= 0:
            continue
        prev = [h for h in hist[:i] if mb - h[0] >= 6]
        ma, sa = prev[-1] if prev else (0, {"home": zero, "away": zero})
        win = mb - ma
        dh = {k: max(0, (sb["home"][k] or 0) - (sa["home"][k] or 0)) for k in sb["home"]}
        da = {k: max(0, (sb["away"][k] or 0) - (sa["away"][k] or 0)) for k in sb["away"]}
        out.append((mb, _p10(_intensity(dh) / win * 90), _p10(_intensity(da) / win * 90), not prev))
    return out


def l5_goals(team_id, fid_now):
    try:
        games = [g for g in team_last(team_id) if g["fixture"]["id"] != fid_now][:5]
    except Exception:
        return None
    gf = ga = 0
    for g in games:
        home = g["teams"]["home"]["id"] == team_id
        a, b = (g["goals"]["home"] or 0), (g["goals"]["away"] or 0)
        gf, ga = (gf + a, ga + b) if home else (gf + b, ga + a)
    return gf, ga, len(games)


def threat_chart(r, with_l5=False):
    f, fid, minute, m = r["f"], r["fid"], r["minute"], r["m"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    HC, AC = "#6FB6F2", "#F0607A"
    # Tor-Chance der nächsten 10 Min. pro Team (Modell inkl. Druck der letzten Minuten)
    rest = max(95 - minute, 10) if minute < 90 else 5
    k = min(1.0, 10 / rest)
    ph, pa = 1 - math.exp(-m["lh"] * k), 1 - math.exp(-m["la"] * k)
    # Match (ganzes Spiel) vs. zuletzt
    snap = _snap(r["S"])
    ih, ia = _isnap(snap["home"]), _isnap(snap["away"])
    p_match = 1 - (1 - _p10(ih / max(minute, 1) * 90)) * (1 - _p10(ia / max(minute, 1) * 90))
    ser = threat_series(fid)
    real = [x for x in ser if not x[3]]
    p_rec = (1 - (1 - real[-1][1]) * (1 - real[-1][2])) if real else None
    # Grafik
    W, Hh, L, T, B = 320, 150, 26, 8, 18
    end = max(90, minute + 3)
    X = lambda mn: L + mn / end * (W - L - 4)
    Y = lambda p: T + (1 - min(p, 1)) * (Hh - T - B)
    grid = "".join(f'<line x1="{L}" y1="{Y(p):.1f}" x2="{W - 4}" y2="{Y(p):.1f}" stroke="#ffffff14" stroke-width="0.6"/>'
                   f'<text x="{L - 4}" y="{Y(p) + 3:.1f}" font-size="7.5" fill="#8a8a8a" text-anchor="end">{int(p * 100)}%</text>'
                   for p in (0, .25, .5, .75, 1))
    grid += "".join(f'<text x="{X(mn):.1f}" y="{Hh - 5}" font-size="7.5" fill="#8a8a8a" text-anchor="{"end" if mn == 90 else "middle"}">{mn}\'</text>'
                    for mn in (0, 15, 30, 45, 60, 75, 90))
    grid += f'<line x1="{X(45):.1f}" y1="{T}" x2="{X(45):.1f}" y2="{Hh - B}" stroke="#ffffff22" stroke-dasharray="2 3"/>'
    def path(idx, col):
        if not ser:
            return ""
        d, est_d, prev_y, ma = "", "", None, 0
        for x in ser:
            mb, p, est = x[0], x[idx], x[3]
            y = Y(p)
            seg = (f"M{X(ma):.1f},{prev_y:.1f}L{X(ma):.1f},{y:.1f}" if prev_y is not None else "") + f"M{X(ma):.1f},{y:.1f}L{X(mb):.1f},{y:.1f}"
            if est:
                est_d += seg
            else:
                d += seg
            prev_y, ma = y, mb
        out = ""
        if est_d:
            out += f'<path d="{est_d}" fill="none" stroke="{col}" stroke-width="1.4" opacity=".5" stroke-dasharray="3 2"/>'
        if d:
            out += f'<path d="{d}" fill="none" stroke="{col}" stroke-width="1.8" stroke-linejoin="round"/>'
        return out
    lines = path(1, HC) + path(2, AC)
    hid = f["teams"]["home"]["id"]
    def val_at(mn, idx):
        v = [x for x in ser if x[0] <= mn + 1]
        return v[-1][idx] if v else 0.3
    marks = ""
    for e in f.get("events") or []:
        t, det = e.get("type"), norm(e.get("detail", ""))
        if t == "Goal" and "missed" not in det:
            mn = (e.get("time") or {}).get("elapsed") or 0
            ishome = (e.get("team") or {}).get("id") == hid
            col = HC if ishome else AC
            y = Y(val_at(mn, 1 if ishome else 2)) - 2
            marks += (f'<circle cx="{X(mn):.1f}" cy="{max(y, T + 6):.1f}" r="6" fill="#fff" stroke="{col}" stroke-width="1.6"/>'
                      f'<text x="{X(mn):.1f}" y="{max(y, T + 6) + 3:.1f}" font-size="7.5" text-anchor="middle">⚽</text>')
        elif t == "Card" and "red" in det:
            mn = (e.get("time") or {}).get("elapsed") or 0
            marks += f'<rect x="{X(mn) - 2.5:.1f}" y="{Hh - B - 9}" width="5" height="7" rx="1" fill="#E5383B"/>'
    now = f'<line x1="{X(minute):.1f}" y1="{T}" x2="{X(minute):.1f}" y2="{Hh - B}" stroke="#4ADE80" stroke-width="1"/>'
    svg = (f'<svg viewBox="0 0 {W} {Hh}" width="100%" style="display:block">{grid}{now}{lines}{marks}</svg>')
    # Kopf
    tot = ph + pa
    wh = ph / tot * 100 if tot else 50
    def chip(txt, gold=False):
        st_ = ("border:1px solid #C9A227;background:#3A3214;color:#F4D35E" if gold else "border:1px solid #3a3a3a;color:#ddd")
        return f'<span style="{st_};border-radius:8px;padding:3px 9px;font-weight:600;font-size:.85rem">{txt}</span>'
    l5 = ""
    if with_l5:
        a, b = l5_goals(hid, fid), l5_goals(f["teams"]["away"]["id"], fid)
        def cell(v, col):
            return (f'<span style="color:{col};font-weight:700">{v[0]}</span> <span style="color:#999">GF</span> '
                    f'<span style="color:{col};font-weight:700;margin-left:6px">{v[1]}</span> <span style="color:#999">GA</span>') if v else "–"
        l5 = (f'<div style="display:grid;grid-template-columns:1fr auto;gap:2px 10px;margin:6px 0 2px;font-size:.88rem">'
              f'<span style="color:{HC}">{H(home)}</span><span>{cell(a, HC)}</span>'
              f'<span style="color:{AC}">{H(away)}</span><span>{cell(b, AC)}</span></div>'
              f'<div style="color:#888;font-size:.72rem">GF/GA = Tore / Gegentore in den letzten 5 Spielen</div>')
    rec_gold = p_rec is not None and p_rec > p_match * 1.15
    head = (f'<div style="display:flex;align-items:center;gap:8px;margin-top:6px">'
            f'<span style="background:#16324A;color:{HC};border-radius:8px;padding:3px 8px;font-weight:700">{de(ph * 100, 0)} %</span>'
            f'<div style="flex:1;height:6px;border-radius:4px;background:#2a2a2a;position:relative;overflow:hidden">'
            f'<i style="position:absolute;left:0;top:0;bottom:0;width:{wh * min(tot, 1):.1f}%;background:{HC}"></i>'
            f'<i style="position:absolute;right:0;top:0;bottom:0;width:{(100 - wh) * min(tot, 1):.1f}%;background:{AC}"></i></div>'
            f'<span style="background:#3A1620;color:{AC};border-radius:8px;padding:3px 8px;font-weight:700">{de(pa * 100, 0)} %</span></div>'
            f'<div style="color:#999;font-size:.72rem;margin-top:3px">Chance auf ein Tor in den nächsten 10 Min. pro Team</div>'
            f'<div style="display:flex;justify-content:space-between;margin:8px 0 2px">'
            f'{chip(f"Spiel {de(p_match * 100, 0)} %")}'
            f'{chip(f"Zuletzt {de(p_rec * 100, 0)} %" if p_rec is not None else "Zuletzt –", gold=rec_gold)}</div>')
    note = ("Kurve füllt sich, solange die App offen ist (alle 2 Min.). Gestrichelt = Durchschnitt vor dem ersten Abruf."
            if len(real) < 3 else f"Tor-Gefahr nächste 10 Min. · {len(real)} Messpunkte")
    return (f'<div style="background:#141414;border-radius:14px;padding:12px 12px 8px;margin-top:10px;color:#eee">'
            f'<div style="display:flex;justify-content:space-between;font-size:.8rem"><b style="color:{HC}">● {H(home)}</b>'
            f'<b style="letter-spacing:.04em;color:#bbb">TOR-GEFAHR</b><b style="color:{AC}">{H(away)} ●</b></div>'
            f'{l5}{head}{svg}<div style="color:#888;font-size:.72rem">{H(note)}</div></div>')


# ======================= 🏀 BASKETBALL (API-Basketball von API-Sports, gleicher Key) =======================
BB = "https://v1.basketball.api-sports.io"
BB_LIVE = ("Q1", "Q2", "Q3", "Q4", "OT", "BT", "HT")
BB_TOP = [12, 120, 117, 194, 52, 104, 45, 31, 202, 132, 40]   # NBA, EuroLeague, EuroCup, Liga ACB, BBL ... (IDs werden nur für die Sortierung genutzt)


def bb_get(path, **params):
    r = requests.get(BB + path, params=params, headers={"x-apisports-key": AF_KEY}, timeout=20)
    if r.status_code in (401, 403):
        raise RuntimeError("API-Basketball nimmt den Key nicht an. Im API-Sports-Dashboard prüfen, ob „Basketball“ freigeschaltet ist (gleicher Key wie Fußball).")
    r.raise_for_status()
    js = r.json()
    if js.get("errors"):
        raise RuntimeError(f"API-Basketball meldet: {js['errors']}")
    st.session_state["bb_left"] = r.headers.get("x-ratelimit-requests-remaining", "?")
    return js.get("response", [])


@st.cache_data(ttl=90, show_spinner=False)
def bb_games(date):
    return bb_get("/games", date=date, timezone="Europe/Berlin")


@st.cache_data(ttl=900, show_spinner=False)
def bb_odds(gid):
    r = bb_get("/odds", game=gid)
    return r[0].get("bookmakers", []) if r else []


@st.cache_data(ttl=90, show_spinner=False)
def bb_stats(gid):
    return bb_get("/games/statistics/teams", id=gid)


def bb_qlen(g):
    lg = norm(g["league"].get("name", ""))
    return 12 if (g["league"].get("id") == 12 or lg in ("nba", "wnba") or "nba" in lg) else 10


def bb_state(g):
    """Gespielte Minuten, Gesamtlänge, Spielstand."""
    qlen = bb_qlen(g)
    total = 4 * qlen
    stt = g.get("status") or {}
    short = stt.get("short", "")
    sc = g.get("scores") or {}
    hs, as_ = (sc.get("home") or {}).get("total") or 0, (sc.get("away") or {}).get("total") or 0
    timer = fnum(stt.get("timer"))
    if short in ("Q1", "Q2", "Q3", "Q4"):
        q = int(short[1])
        inq = min(max(timer if timer is not None else qlen / 2, 0), qlen)
        el = (q - 1) * qlen + inq
    elif short == "HT":
        el = 2 * qlen
    elif short == "BT":
        done = sum(1 for k in ("quarter_1", "quarter_2", "quarter_3", "quarter_4") if (sc.get("home") or {}).get(k) is not None)
        el = max(done, 1) * qlen
    elif short == "OT":
        el, total = total + (timer or 2.5), total + 5
    else:
        el = 0
    return {"el": min(el, total), "total": total, "qlen": qlen, "hs": int(hs), "as": int(as_), "short": short}


def _phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bb_model(g, prior_margin=0.0, prior_total=None):
    """Siegchance (Normalverteilung der Endstands-Differenz) und Punkte-Prognose."""
    s_ = bb_state(g)
    nba = s_["qlen"] == 12
    sigma_full = 13.5 if nba else 12.0
    avg_total = 228.0 if nba else 160.0
    el, tot = s_["el"], s_["total"]
    rem = max(tot - el, 0)
    frac = rem / tot if tot else 0
    lead = s_["hs"] - s_["as"]
    exp_margin = lead + prior_margin * frac
    sd = max(sigma_full * math.sqrt(frac), 0.5)
    # 0,85: etwas breitere Ränder (Aufholjagden kommen öfter vor als die Normalverteilung sagt)
    p_home = _phi(0.85 * exp_margin / sd) if rem > 0 else (1.0 if lead > 0 else 0.0 if lead < 0 else 0.5)
    if rem > 2:
        p_home = min(max(p_home, 0.01), 0.99)
    cur = s_["hs"] + s_["as"]
    base_rate = (prior_total or avg_total) / tot
    if el >= 4:
        live_rate = cur / el
        w = min(el / tot, 0.75)
        rate = w * live_rate + (1 - w) * base_rate
    else:
        rate = base_rate
    proj = cur + rate * rem
    pace = (cur / el) / base_rate if el >= 4 else 1.0
    return {**s_, "lead": lead, "p_home": p_home, "proj": proj, "rem": rem, "pace": pace, "sd_tot": max((18.0 if nba else 15.0) * math.sqrt(frac), 1.0)}


# ---------------- 🏀 Über/Unter Punkte ----------------
def _phi_inv(p):
    p = min(max(p, 1e-6), 1 - 1e-6)
    lo, hi = -8.0, 8.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _phi(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def bb_sd_full(g):
    return 18.0 if bb_qlen(g) == 12 else 15.0     # Streuung der Gesamtpunkte (NBA größer)


def bb_totals(books):
    """Alle Über/Unter-Linien aller Buchmacher -> {linie: {"O": [(q, buchmacher)], "U": [...]}}, Name des Marktes"""
    by_name = {}
    for bk in books or []:
        for bet in bk.get("bets", []):
            nm = norm(bet.get("name", ""))
            if nm not in ("over/under", "over/under (incl. overtime)", "total points", "total points (incl. overtime)"):
                continue
            for v in bet.get("values", []):
                mm = re.match(r"(over|under)\s*([\d.]+)", norm(str(v.get("value", ""))))
                q = fnum(v.get("odd"))
                if mm and q and q > 1:
                    ln = float(mm.group(2))
                    by_name.setdefault(nm, {}).setdefault(ln, {"O": [], "U": []})["O" if mm.group(1) == "over" else "U"].append((q, bk.get("name", "?")))
    if not by_name:
        return {}, ""
    nm = max(by_name, key=lambda k: sum(len(d["O"]) + len(d["U"]) for d in by_name[k].values()))
    return by_name[nm], ("inkl. Verlängerung" if "overtime" in nm else "")


def bb_fair_total(lines):
    """Faire Gesamtpunkte (Median) aus der Hauptlinie: Pinnacle bevorzugt, sonst Schnitt aller Buchmacher."""
    import statistics
    ests = []
    pin = None
    for ln, d in lines.items():
        ob, ub = dict((b, q) for q, b in d["O"]), dict((b, q) for q, b in d["U"])
        for b in set(ob) & set(ub):
            s_ = 1 / ob[b] + 1 / ub[b]
            if not 1.0 < s_ < 1.2:
                continue
            po = (1 / ob[b]) / s_
            if 0.35 <= po <= 0.65:      # nur Linien nahe der Mitte sind verlässlich
                ests.append((ln, po, b))
                if "pinnacle" in norm(b) and (pin is None or abs(po - 0.5) < abs(pin[1] - 0.5)):
                    pin = (ln, po, b)
    if not ests:
        return None, None, None
    if pin:
        return pin[0], pin[1], "Pinnacle"
    ln = statistics.median(e[0] for e in ests)
    near = [e for e in ests if abs(e[0] - ln) < 0.01] or ests
    return ln, statistics.median(e[1] for e in near), f"Schnitt {len(set(e[2] for e in ests))} Buchmacher"


def bb_ou_pre_block(g, books, home, away):
    lines, ot = bb_totals(books)
    if not lines:
        st.markdown('<div class="wr-h2">🏀 Über/Unter Punkte</div><div class="wr-card">Keine Über/Unter-Quoten für dieses Spiel.</div>', unsafe_allow_html=True)
        return
    sd = bb_sd_full(g)
    mline, mpo, src = bb_fair_total(lines)
    mu = (mline + sd * _phi_inv(mpo)) if mline is not None else None
    rows, best = "", None
    show = sorted(lines)
    if mu is not None:
        show = sorted([ln for ln in lines if abs(ln - mu) <= 9], key=lambda ln: ln)[:9] or sorted(lines, key=lambda ln: abs(ln - mu))[:5]
    for ln in show:
        d = lines[ln]
        po = 1 - _phi((ln - mu) / sd) if mu is not None else None
        cells = ""
        for side, lab in (("O", "Über"), ("U", "Unter")):
            if not d[side]:
                cells += f'<div class="wr-small">{lab}: –</div>'
                continue
            q, b = max(d[side])
            p = (po if side == "O" else 1 - po) if po is not None else None
            val = (p * q - 1) * 100 if p is not None else None
            ok = Q_MIN <= q <= Q_MAX
            col = ("var(--mut)" if not (Q_MIN <= q <= Q_MAX) or val is None else "var(--good)" if val >= VALUE_MIN
                   else "var(--bad)" if val < 0 else "inherit")
            if val is not None and ok and val >= 0 and (best is None or val > best[0]):
                best = (val, f"{lab} {de(ln, 1)}", q, b, p)
            cells += (f'<div><b>{lab}</b> <b style="font-size:1.1rem;color:var(--good)">{de(q)}</b> <span class="wr-small">{H(b)}</span><br>'
                      f'<span class="wr-small">Chance {de(p * 100, 0) + " %" if p is not None else "–"} · Value '
                      f'<b style="color:{col}">{(("+" if val >= 0 else "") + de(val, 1) + " %") if val is not None else "–"}</b></span></div>')
        is_main = mline is not None and abs(ln - mline) < 0.01
        rows += (f'<div style="padding:8px 0;border-top:1px solid var(--line)"><div style="font-weight:700;margin-bottom:3px">Linie {de(ln, 1)}'
                 f'{" <span class=wr-small>· Hauptlinie</span>" if is_main else ""}</div>'
                 f'<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">{cells}</div></div>')
    head = (f'<div>Faire Gesamtpunkte: <b style="font-size:1.25rem">{de(mu, 1)}</b> <span class="wr-small">aus {H(src)}{" · " + ot if ot else ""}</span></div>'
            if mu is not None else '<div class="wr-small">Keine faire Linie berechenbar (zu wenige Quoten).</div>')
    if best:
        L = "go" if best[0] >= VALUE_MIN else "small"
        tip = (f'<div class="wr-tip {L}" style="margin-top:8px"><h4><span class="wr-amp {L}">{"Value" if L == "go" else "knapp"}</span>{H(best[1])} Punkte</h4>'
               f'<div class="wr-q">{de(best[2])}<small>{H(best[3])}</small></div>'
               f'<div class="wr-chips"><div><span>Chance</span><b>{de(best[4] * 100, 0)} %</b></div><div><span>Faire Quote</span><b>{de(1 / best[4])}</b></div>'
               f'<div><span>Value</span><b>+{de(best[0], 1)} %</b></div></div></div>')
    else:
        tip = '<p class="wr-small" style="margin:8px 0 0">Kein Value in deinem Quotenbereich (1,70–2,50) – alle Linien fair bepreist.</p>'
    st.markdown('<div class="wr-h2">🏀 Über/Unter Punkte</div><div class="wr-card">' + head + tip + rows
                + '<p class="wr-small" style="margin:6px 0 0">Grün = beste Quote mit Buchmacher. Chance = Normalverteilung um die faire Gesamtpunktzahl '
                  f'(Streuung ±{de(sd, 0)} Punkte).</p></div>', unsafe_allow_html=True)


def bb_ladder(m, step=4, n=2):
    """Live: Chancen für Linien rund um die Prognose (ohne Quoten-Eingabe)."""
    c = math.floor(m["proj"]) + 0.5
    out = []
    for k in range(-n, n + 1):
        ln = c + k * step
        po = 1 - _phi((ln - m["proj"]) / m["sd_tot"])
        out.append((ln, po))
    return out


def bb_ladder_html(m, full=False):
    lad = bb_ladder(m, step=3 if full else 5, n=3 if full else 1)
    if not full:
        return ('<div class="wr-small" style="margin-top:4px">Über/Unter: ' + " · ".join(
            f'<b>{de(ln, 1)}</b> Über {de(po * 100, 0)} %' for ln, po in lad) + '</div>')
    rows = ""
    for ln, po in lad:
        pu = 1 - po
        rows += (f'<div style="display:grid;grid-template-columns:70px 1fr 1fr;gap:6px;padding:6px 0;border-top:1px solid var(--line)">'
                 f'<b>{de(ln, 1)}</b>'
                 f'<span>Über <b>{de(po * 100, 0)} %</b><br><span class="wr-small">fair {de(1 / po) if po > 0.01 else "–"} · ab {de(1.05 / po) if po > 0.01 else "–"}</span></span>'
                 f'<span>Unter <b>{de(pu * 100, 0)} %</b><br><span class="wr-small">fair {de(1 / pu) if pu > 0.01 else "–"} · ab {de(1.05 / pu) if pu > 0.01 else "–"}</span></span></div>')
    return rows


def bb_quarters(g):
    sc = g.get("scores") or {}
    cells = ""
    for k, lab in (("quarter_1", "Q1"), ("quarter_2", "Q2"), ("quarter_3", "Q3"), ("quarter_4", "Q4"), ("over_time", "OT")):
        h, a = (sc.get("home") or {}).get(k), (sc.get("away") or {}).get(k)
        if h is None and a is None:
            continue
        cells += (f'<div style="text-align:center;min-width:44px"><div class="wr-small">{lab}</div>'
                  f'<b style="color:{"#2E9E5B" if (h or 0) > (a or 0) else "inherit"}">{h if h is not None else "–"}</b>:'
                  f'<b style="color:{"#4361EE" if (a or 0) > (h or 0) else "inherit"}">{a if a is not None else "–"}</b></div>')
    return f'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:6px">{cells}</div>' if cells else ""


def bb_run(g):
    """Lauf: Wer hat das letzte (laufende) Viertel gewonnen?"""
    sc = g.get("scores") or {}
    last = None
    for k in ("over_time", "quarter_4", "quarter_3", "quarter_2", "quarter_1"):
        h, a = (sc.get("home") or {}).get(k), (sc.get("away") or {}).get(k)
        if h is not None and a is not None and (h or a):
            last = (k, h, a)
            break
    if not last:
        return ""
    k, h, a = last
    lab = {"quarter_1": "1. Viertel", "quarter_2": "2. Viertel", "quarter_3": "3. Viertel", "quarter_4": "4. Viertel", "over_time": "Verlängerung"}[k]
    home, away = g["teams"]["home"]["name"], g["teams"]["away"]["name"]
    d = h - a
    if abs(d) >= 6:
        return f'🔥 Lauf: <b>{H(home if d > 0 else away)}</b> gewinnt das {lab} {max(h, a)}:{min(h, a)}'
    return f'➖ {lab} ausgeglichen ({h}:{a})'


def bb_card(g):
    m = bb_model(g)
    home, away = g["teams"]["home"]["name"], g["teams"]["away"]["name"]
    stt = g.get("status") or {}
    qtxt = {"HT": "Halbzeit", "BT": "Viertelpause", "OT": "Verlängerung"}.get(m["short"], f'{m["short"]}' + (f' · {stt.get("timer")}\'' if stt.get("timer") else ""))
    fav_p = max(m["p_home"], 1 - m["p_home"])
    fav = home if m["p_home"] >= 0.5 else away
    sieg = (f'<b>{H(fav)}</b> gewinnt sehr wahrscheinlich' if fav_p >= 0.85 else f'<b>{H(fav)}</b> ist vorne' if fav_p >= 0.6 else "Offenes Spiel")
    pace_w = "🔥 sehr schnell" if m["pace"] >= 1.12 else "⚡ schnell" if m["pace"] >= 1.04 else "➖ normal" if m["pace"] >= 0.94 else "🧊 langsam"
    return ('<div class="wr-card">'
            f'<div class="wr-game" style="font-size:1.2rem"><span class="h">{H(home)}</span> {m["hs"]}:{m["as"]} <span class="a">{H(away)}</span></div>'
            f'<div class="wr-meta">{H(qtxt)} · {H(g["league"].get("name", ""))} · {H((g.get("country") or {}).get("name", ""))}</div>'
            f'<div style="margin-top:8px">🏆 {sieg} · Siegchance {H(home)} {de(m["p_home"] * 100, 0)} % · {H(away)} {de((1 - m["p_home"]) * 100, 0)} %</div>'
            f'<div class="wr-bar" style="margin-top:6px"><i style="width:{m["p_home"] * 100:.1f}%;background:#2E9E5B"></i><i style="width:{(1 - m["p_home"]) * 100:.1f}%;background:#4361EE"></i></div>'
            f'<div style="margin-top:6px">🏀 Punkte-Prognose: <b>{de(m["proj"], 0)}</b> (jetzt {m["hs"] + m["as"]}) · Tempo {pace_w} ({de(m["pace"], 2)}×)</div>'
            + (bb_ladder_html(m) if m["rem"] > 0 else "")
            + (f'<div style="margin-top:4px">{bb_run(g)}</div>' if bb_run(g) else "")
            + bb_quarters(g) + '</div>')


def bb_pick_pre(books):
    """Pinnacle (sonst Median): Sieger, Handicap-Hauptlinie, Over/Under-Hauptlinie."""
    import statistics
    ml, sp, tl = {}, {}, {}
    pin_ml = None
    for bk in books or []:
        is_pin = "pinnacle" in norm(bk.get("name", ""))
        for bet in bk.get("bets", []):
            name = norm(bet.get("name", ""))
            vals = bet.get("values", [])
            if name in ("home/away", "moneyline", "3way result") and name != "3way result":
                d = {norm(v.get("value", "")): fnum(v.get("odd")) for v in vals}
                if d.get("home") and d.get("away"):
                    ml.setdefault("pairs", []).append((d["home"], d["away"]))
                    if is_pin:
                        pin_ml = (d["home"], d["away"])
            elif name in ("over/under", "over/under (incl. overtime)", "total points"):
                lines = {}
                for v in vals:
                    mm = re.match(r"(over|under)\s*([\d.]+)", norm(v.get("value", "")))
                    if mm and fnum(v.get("odd")):
                        lines.setdefault(float(mm.group(2)), {})[mm.group(1)] = fnum(v.get("odd"))
                best = min((abs(d_["over"] - d_["under"]), ln) for ln, d_ in lines.items() if "over" in d_ and "under" in d_) if lines else None
                if best:
                    tl.setdefault("lines", []).append((best[1], lines[best[1]]["over"], lines[best[1]]["under"]))
            elif name in ("asian handicap", "handicap result", "point spread"):
                lines = {}
                for v in vals:
                    mm = re.match(r"(home|away)\s*([+-]?[\d.]+)", norm(v.get("value", "")))
                    if mm and fnum(v.get("odd")):
                        ln = float(mm.group(2)) if mm.group(1) == "home" else -float(mm.group(2))
                        lines.setdefault(ln, {})[mm.group(1)] = fnum(v.get("odd"))
                best = min((abs(d_["home"] - d_["away"]), ln) for ln, d_ in lines.items() if "home" in d_ and "away" in d_) if lines else None
                if best:
                    sp.setdefault("lines", []).append(best[1])
    out = {"n": len(books or [])}
    pair = pin_ml or (tuple(statistics.median(x) for x in zip(*ml["pairs"])) if ml.get("pairs") else None)
    if pair:
        s_ = 1 / pair[0] + 1 / pair[1]
        out.update(q_home=pair[0], q_away=pair[1], p_home=(1 / pair[0]) / s_, margin=(s_ - 1) * 100, src="Pinnacle" if pin_ml else "Schnitt")
        if ml.get("pairs"):
            out["best_home"] = max(p[0] for p in ml["pairs"])
            out["best_away"] = max(p[1] for p in ml["pairs"])
    if tl.get("lines"):
        ln = statistics.median(x[0] for x in tl["lines"])
        near = min(tl["lines"], key=lambda x: abs(x[0] - ln))
        out.update(total=near[0], q_over=near[1], q_under=near[2])
    if sp.get("lines"):
        out["spread"] = statistics.median(sp["lines"])   # Heim-Handicap, z. B. -5.5 = Heim Favorit mit 5,5
    return out


def bb_prior(pre):
    if pre.get("spread") is not None:
        return -pre["spread"]
    if pre.get("p_home"):
        p = min(max(pre["p_home"], 0.02), 0.98)
        lo, hi = -40.0, 40.0
        for _ in range(40):
            mid = (lo + hi) / 2
            if _phi(mid / 12.0) < p:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2
    return 0.0


def bb_stat_bars(st_list, home, away):
    if not st_list or len(st_list) < 2:
        return ""
    t = {0: st_list[0], 1: st_list[1]}
    def gv(d, *path):
        for k in path:
            d = (d or {}).get(k) if isinstance(d, dict) else None
        return fnum(d)
    rows = [("Wurfquote", ("field_goals", "percentage"), "%"), ("Dreier-Quote", ("threepoint_goals", "percentage"), "%"),
            ("Rebounds", ("rebounds", "total"), ""), ("Assists", ("assists",), ""), ("Ballverluste", ("turnovers",), ""),
            ("Steals", ("steals",), ""), ("Blocks", ("blocks",), "")]
    html = ""
    for lab, path, unit in rows:
        a, b = gv(t[0], *path), gv(t[1], *path)
        if a is None or b is None:
            continue
        tot = (a + b) or 1
        better_home = a < b if lab == "Ballverluste" else a > b
        html += (f'<div class="wr-stat"><span class="n" style="color:var(--h)">{de(a, 0)}{unit}</span><div class="bar"><small>{lab}{" (weniger = besser)" if lab == "Ballverluste" else ""}</small>'
                 f'<span class="l"><i style="width:{a / tot * 100:.0f}%"></i></span><span class="r"><i style="width:{b / tot * 100:.0f}%"></i></span></div>'
                 f'<span class="n" style="color:var(--a)">{de(b, 0)}{unit}</span></div>')
    return f'<div class="wr-h2">Wer ist besser?</div><div class="wr-card">{html}</div>' if html else ""


def bb_detail(bank):
    g = (st.session_state.get("bb_detail") or {}).get("g")
    if st.button("‹ Zurück", key="bb_back"):
        st.session_state["bb_detail"] = None
        st.rerun()
    if not g:
        return
    gid = g["id"]
    try:
        fresh = next((x for x in bb_games(g["date"][:10]) if x["id"] == gid), g)
    except Exception:
        fresh = g
    g = fresh
    home, away = g["teams"]["home"]["name"], g["teams"]["away"]["name"]
    try:
        books = bb_odds(gid)
        pre = bb_pick_pre(books)
    except Exception:
        books, pre = [], {}
    live = (g.get("status") or {}).get("short") in BB_LIVE
    m = bb_model(g, bb_prior(pre), pre.get("total"))
    if live:
        st.markdown(bb_card(g), unsafe_allow_html=True)
    else:
        st.markdown(f'<div class="wr-card"><div class="wr-game"><span class="h">{H(home)}</span> – <span class="a">{H(away)}</span></div>'
                    f'<div class="wr-meta">{H(g["date"][11:16])} Uhr · {H(g["league"].get("name", ""))}</div></div>', unsafe_allow_html=True)
    if live:
        bb_live_odds_block(g, m, pre, home, away, bank)
    else:
        bb_ou_pre_block(g, books, home, away)
        bb_pre_odds_block(pre, home, away)
    if live:
        try:
            st.markdown(bb_stat_bars(bb_stats(gid), home, away), unsafe_allow_html=True)
        except Exception:
            pass
    st.markdown('<p class="wr-small">Siegchance: Normalverteilung der Endstands-Differenz (Führung + Vorab-Handicap, Rest-Spielzeit). '
                'Punkte-Prognose: aktuelles Tempo, mit der Vorab-Linie gemischt. Wetten ab 18.</p>', unsafe_allow_html=True)


def _bb_row(label, q, p, note=""):
    val = (p * q - 1) * 100 if (p is not None and q) else None
    in_plan = q is not None and Q_MIN <= q <= Q_MAX
    col = ("var(--mut)" if (q and not Q_MIN <= q <= Q_MAX) else "var(--good)" if (val is not None and val >= VALUE_MIN)
           else "var(--bad)" if (val is not None and val < 0) else "inherit")
    html_ = ('<div style="padding:8px 0;border-top:1px solid var(--line)">'
             f'<div style="display:flex;justify-content:space-between;gap:8px"><b>{H(label)}</b><span style="white-space:nowrap"><b style="font-size:1.1rem">{de(q) if q else "–"}</b>'
             f' · Value <b style="color:{col}">{("+" if val >= 0 else "") + de(val, 0) + " %" if val is not None else "–"}</b></span></div>'
             f'<div class="wr-small">Chance {de(p * 100, 0) if p is not None else "–"} %' + (f' · Mindestquote {de(1.05 / p)}' if p else "")
             + (f' · {note}' if note else "") + ('' if in_plan or not q else ' · <i>außerhalb deines Plans</i>') + '</div></div>')
    return html_, val, in_plan


def bb_pre_odds_block(pre, home, away):
    rows, tips = "", []
    if pre.get("q_home"):
        for lab, q, p in ((f"Sieg {home}", pre.get("best_home", pre["q_home"]), pre["p_home"]), (f"Sieg {away}", pre.get("best_away", pre["q_away"]), 1 - pre["p_home"])):
            h_, val, ok = _bb_row(lab, q, p, f"faire Quote {de(1 / p)} ({pre.get('src', '')})")
            rows += h_
            if ok and val is not None and val >= VALUE_MIN:
                tips.append(f"✅ {lab} @ {de(q)} · Value +{de(val, 0)} %")
    info = []
    if pre.get("spread") is not None:
        info.append(f"Handicap: {H(home)} {'+' if pre['spread'] > 0 else ''}{de(pre['spread'], 1)}")
    if pre.get("margin") is not None:
        info.append(f"Marge {de(pre['margin'], 1)} % · faire Quote aus {H(pre.get('src', ''))} · {pre.get('n', 0)} Buchmacher")
    st.markdown('<div class="wr-h2">💶 Sieger-Quoten vor dem Spiel</div><div class="wr-card">'
                + (rows or '<p class="wr-small">Keine Quoten für dieses Spiel.</p>')
                + "".join(f'<p style="margin:6px 0">{H(t)}</p>' for t in tips)
                + (f'<p class="wr-small" style="margin:6px 0 0">{" · ".join(info)}</p>' if info else "") + '</div>', unsafe_allow_html=True)


def bb_live_odds_block(g, m, pre, home, away, bank):
    """Live: API-Basketball liefert keine Live-Quoten – faire Live-Quoten + Eingabe deiner Quote."""
    gid = g["id"]
    ph = m["p_home"]
    lo, hi = m["proj"] - 1.28 * m["sd_tot"], m["proj"] + 1.28 * m["sd_tot"]
    vor = ""
    if pre.get("q_home"):
        vor = f' · vor dem Spiel: {H(home)} {de(pre["q_home"])} / {H(away)} {de(pre["q_away"])}' + (f' · Linie {de(pre["total"], 1)}' if pre.get("total") else "")
    st.markdown('<div class="wr-h2">💶 Faire Live-Quoten (laut Modell)</div><div class="wr-card">'
                f'<div>🏆 Sieg {H(home)}: <b>{de(ph * 100, 0)} %</b> → faire Quote <b>{de(1 / ph) if ph > 0.01 else "–"}</b> · Mindestquote {de(1.05 / ph) if ph > 0.01 else "–"}</div>'
                f'<div>🏆 Sieg {H(away)}: <b>{de((1 - ph) * 100, 0)} %</b> → faire Quote <b>{de(1 / (1 - ph)) if ph < 0.99 else "–"}</b> · Mindestquote {de(1.05 / (1 - ph)) if ph < 0.99 else "–"}</div>'
                f'<div style="margin-top:6px">🏀 Punkte-Prognose <b>{de(m["proj"], 0)}</b> (80 % zwischen {de(lo, 0)} und {de(hi, 0)})</div>'
                f'<div style="margin-top:8px;font-weight:700">Über/Unter-Linien (Chance · faire Quote · ab = Mindestquote)</div>' + bb_ladder_html(m, full=True) +
                f'<p class="wr-small" style="margin:6px 0 0">API-Basketball liefert keine Live-Quoten. Unten Live-Linie und Quoten aus deiner App eintippen – dann rechnet die App den Value{vor}.</p></div>',
                unsafe_allow_html=True)
    c1, c2 = st.columns(2)
    with c1:
        line = st.number_input("Live-Punktelinie", min_value=50.0, max_value=350.0, step=0.5, format="%.1f",
                               value=min(max(float(round(m["proj"]) + 0.5), 50.0), 350.0), key=f"bbl_line_{gid}")
        q_over = st.number_input("Quote Über", min_value=1.0, max_value=20.0, value=1.90, step=0.01, format="%.2f", key=f"bbl_qo_{gid}")
        q_home = st.number_input(f"Quote Sieg {home[:14]}", min_value=1.0, max_value=50.0, value=1.0, step=0.01, format="%.2f", key=f"bbl_qh_{gid}")
    with c2:
        st.markdown('<div style="height:68px"></div>', unsafe_allow_html=True)
        q_under = st.number_input("Quote Unter", min_value=1.0, max_value=20.0, value=1.90, step=0.01, format="%.2f", key=f"bbl_qu_{gid}")
        q_away = st.number_input(f"Quote Sieg {away[:14]}", min_value=1.0, max_value=50.0, value=1.0, step=0.01, format="%.2f", key=f"bbl_qa_{gid}")
    p_over = 1 - _phi((line - m["proj"]) / m["sd_tot"])
    rows, tips = "", []
    for lab, q, p in ((f"Über {de(line, 1)}", q_over, p_over), (f"Unter {de(line, 1)}", q_under, 1 - p_over),
                      (f"Sieg {home}", q_home if q_home > 1.0 else None, ph), (f"Sieg {away}", q_away if q_away > 1.0 else None, 1 - ph)):
        if q is None:
            continue
        h_, val, ok = _bb_row(lab, q, p)
        rows += h_
        if ok and val is not None and val >= VALUE_MIN:
            tips.append(f"✅ {lab} @ {de(q)} · Value +{de(val, 0)} % · Einsatz {de(bank_stake('go', bank))} €")
    st.markdown('<div class="wr-card">' + rows + ("".join(f'<p style="margin:6px 0">{H(t)}</p>' for t in tips) if tips else
                '<p class="wr-small" style="margin:6px 0 0">Kein Value mit diesen Quoten. Sieg-Quoten: 1,00 = leer lassen.</p>') + '</div>',
                unsafe_allow_html=True)


def basketball_ui(bank):
    if st.session_state.get("bb_detail"):
        bb_detail(bank)
        return
    t_live, t_pre = st.tabs(["🔴 Live", "📅 Vor dem Spiel"])
    with t_live:
        c1, c2 = st.columns(2)
        with c1:
            st.toggle("Alle Ligen", value=True, key="bb_alle")
        with c2:
            auto = st.toggle("Auto alle 2 Min.", value=True, key="bb_auto")
        st.selectbox("Filter", ["Alle Spiele", "🔥 Über-Kandidaten (schnelles Tempo)", "🧊 Unter-Kandidaten (langsames Tempo)"], key="bb_filter")
        frag = getattr(st, "fragment", None)
        if auto and frag:
            frag(run_every=120)(bb_live_body)()
        else:
            bb_live_body()
    with t_pre:
        bb_pre_body()


def _bb_sort(g):
    return (g["league"].get("id") not in BB_TOP, g.get("timestamp") or 0)


def bb_live_body():
    try:
        games = bb_games(berlin_today(0))
    except Exception as e:
        st.error(f"Basketball-Spiele konnten nicht geladen werden: {e}")
        return
    live = [g for g in games if (g.get("status") or {}).get("short") in BB_LIVE]
    if not st.session_state.get("bb_alle", True):
        live = [g for g in live if g["league"].get("id") in BB_TOP]
    flt = st.session_state.get("bb_filter", "Alle Spiele")
    if flt != "Alle Spiele":
        def pace(g):
            m_ = bb_model(g)
            return m_["pace"] if m_["el"] >= 6 else 1.0
        live = [g for g in live if (pace(g) >= 1.06 if flt.startswith("🔥") else pace(g) <= 0.94)]
    st.markdown(f'<p class="wr-small">{len(live)} Spiele live · 1 Abfrage pro Aktualisierung · API-Basketball übrig heute: {H(st.session_state.get("bb_left", "?"))}</p>',
                unsafe_allow_html=True)
    if not live:
        st.markdown('<div class="wr-card"><b>Gerade kein Basketball live.</b><p class="wr-small">NBA läuft meist nachts (ca. 1–6 Uhr), Europa abends. Siehe „Vor dem Spiel“.</p></div>',
                    unsafe_allow_html=True)
        return
    for g in sorted(live, key=_bb_sort):
        st.markdown(bb_card(g), unsafe_allow_html=True)
        if st.button("📊 Spiel öffnen: Quoten & Statistik ›", key=f"bb_open_{g['id']}", use_container_width=True):
            st.session_state["bb_detail"] = {"g": g}
            st.rerun()


def bb_pre_body():
    tag = st.radio("Tag", ["Heute", "Morgen"], horizontal=True, key="bb_tag", label_visibility="collapsed")
    try:
        games = bb_games(berlin_today(0 if tag == "Heute" else 1))
    except Exception as e:
        st.error(f"Basketball-Spiele konnten nicht geladen werden: {e}")
        return
    pre = sorted([g for g in games if (g.get("status") or {}).get("short") == "NS"], key=_bb_sort)
    st.markdown(f'<p class="wr-small">{len(pre)} Spiele · Quoten beim Öffnen (1 Abfrage pro Spiel)</p>', unsafe_allow_html=True)
    if not pre:
        st.markdown('<div class="wr-card"><b>Keine offenen Spiele.</b></div>', unsafe_allow_html=True)
        return
    leagues = {}
    for g in pre:
        leagues.setdefault(f'{(g.get("country") or {}).get("name", "")} · {g["league"].get("name", "")}', []).append(g)
    for lg, gs in list(leagues.items())[:40]:
        st.markdown(f'<div class="wr-h2" style="font-size:1.05rem">{H(lg)}</div>', unsafe_allow_html=True)
        for g in gs:
            if st.button(f'{g["date"][11:16]}  {g["teams"]["home"]["name"]} – {g["teams"]["away"]["name"]}', key=f"bb_popen_{g['id']}", use_container_width=True):
                st.session_state["bb_detail"] = {"g": g}
                st.rerun()


# ======================= 📒 WETT-TAGEBUCH + ⭐ VERFOLGEN =======================
# Speicher: privates GitHub-Repo (GITHUB_TOKEN + DATA_REPO in den Secrets), sonst nur bis zum App-Neustart.
STORE_PATH = "wetten.json"


@st.cache_resource
def _mem_store():
    return {"data": {"bets": [], "follow": [], "follow_info": {}}, "sha": None, "loaded": False}


def _gh_headers():
    return {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


def store_get():
    ms = _mem_store()
    if not ms["loaded"]:
        ms["loaded"] = True
        if GH_TOKEN and DATA_REPO:
            try:
                r = requests.get(f"https://api.github.com/repos/{DATA_REPO}/contents/{STORE_PATH}", headers=_gh_headers(), timeout=15)
                if r.status_code == 200:
                    import base64
                    js = r.json()
                    data = json.loads(base64.b64decode(js["content"]).decode("utf-8"))
                    data.setdefault("bets", [])
                    data.setdefault("follow", [])
                    data.setdefault("follow_info", {})
                    ms["data"], ms["sha"] = data, js.get("sha")
                    ms["err"] = None
                elif r.status_code != 404:
                    ms["err"] = f"GitHub {r.status_code}: {r.text[:120]}"
            except Exception as e:
                ms["err"] = str(e)
    return ms["data"]


def store_save():
    ms = _mem_store()
    if not (GH_TOKEN and DATA_REPO):
        return False
    import base64
    body = {"message": f"Wetten {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
            "content": base64.b64encode(json.dumps(ms["data"], ensure_ascii=False, indent=1).encode("utf-8")).decode("ascii")}
    if ms.get("sha"):
        body["sha"] = ms["sha"]
    try:
        r = requests.put(f"https://api.github.com/repos/{DATA_REPO}/contents/{STORE_PATH}", headers=_gh_headers(), json=body, timeout=20)
        if r.status_code in (200, 201):
            ms["sha"] = r.json().get("content", {}).get("sha")
            ms["err"] = None
            return True
        if r.status_code == 409:   # jemand anderes hat gespeichert -> neu laden und nochmal
            ms["loaded"] = False
        ms["err"] = f"Speichern fehlgeschlagen: GitHub {r.status_code}"
    except Exception as e:
        ms["err"] = str(e)
    return False


def star_button(fid, key, fixture=None):
    data = store_get()
    on = fid in data["follow"]
    if st.button("⭐ Verfolgt" if on else "☆ Verfolgen", key=key, use_container_width=True):
        if on:
            data["follow"] = [x for x in data["follow"] if x != fid]
            data["follow_info"].pop(str(fid), None)
        else:
            data["follow"].append(fid)
            if fixture:
                data["follow_info"][str(fid)] = {"home": fixture["teams"]["home"]["name"], "away": fixture["teams"]["away"]["name"],
                                                 "kickoff": fixture["fixture"].get("date", ""), "league": fixture["league"].get("name", "")}
        store_save()
        st.rerun()


def _mk_options(minute, gh, ga, live, first_half, home, away):
    g = gh + ga
    opts = [("1X2:1", f"Sieg {home}"), ("1X2:X", "Unentschieden"), ("1X2:2", f"Sieg {away}"),
            ("DC:1X", "Doppelte Chance 1X"), ("DC:X2", "Doppelte Chance X2"), ("DC:12", "Doppelte Chance 12")]
    lines = sorted({g + 0.5, g + 1.5, 2.5} if live else {1.5, 2.5, 3.5})
    for ln in lines:
        opts += [(f"OU:O:{ln}", f"Über {de(ln, 1)} Tore"), (f"OU:U:{ln}", f"Unter {de(ln, 1)} Tore")]
    opts += [("BTTS:Y", "Beide treffen: Ja"), ("BTTS:N", "Beide treffen: Nein")]
    if live:
        opts += [("NG:1", f"Nächstes Tor {home}"), ("NG:0", "Kein Tor mehr"), ("NG:2", f"Nächstes Tor {away}")]
    if first_half:
        opts += [("HT1X2:1", f"1. HZ Sieg {home}"), ("HT1X2:X", "1. HZ Unentschieden"), ("HT1X2:2", f"1. HZ Sieg {away}"),
                 ("HTOU:O:0.5", "1. HZ Über 0,5"), ("HTOU:U:0.5", "1. HZ Unter 0,5"), ("HTOU:O:1.5", "1. HZ Über 1,5"), ("HTOU:U:1.5", "1. HZ Unter 1,5")]
    return opts


def _default_q(code, q):
    m = {"1X2:1": "1", "1X2:X": "X", "1X2:2": "2", "NG:1": "NG1", "NG:0": "NG0", "NG:2": "NG2", "BTTS:Y": "BTTSY", "BTTS:N": "BTTSN",
         "DC:1X": "DC1X", "DC:X2": "DCX2", "DC:12": "DC12", "HT1X2:1": "HT_H1", "HT1X2:X": "HT_HX", "HT1X2:2": "HT_H2"}
    if code in m:
        return q.get(m[code])
    p = code.split(":")
    if p[0] == "OU":
        return q.get(("O" if p[1] == "O" else "U") + p[2])
    if p[0] == "HTOU":
        return q.get(f"HT_H{'O' if p[1] == 'O' else 'U'}{p[2]}")
    return None


def bet_form(f, minute, gh, ga, quotes, bank, live=True, first_half=False):
    fid = f["fixture"]["id"]
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
    with st.expander("💾 Wette speichern", expanded=False):
        opts = _mk_options(minute, gh, ga, live, first_half, home, away)
        labels = {c: l for c, l in opts}
        code = st.selectbox("Wette", [c for c, _ in opts], format_func=lambda c: labels[c], key=f"bf_m_{fid}")
        dq = _default_q(code, quotes) or 1.80
        try:
            dq = min(max(float(dq), 1.01), 100.0)      # Live-Quote kann 1,00 oder über 100 sein -> in erlaubten Bereich
        except Exception:
            dq = 1.80
        with st.form(key=f"bf_form_{fid}_{code}"):
            c1, c2 = st.columns(2)
            with c1:
                q = st.number_input("Deine Quote", min_value=1.01, max_value=100.0, value=float(round(dq, 2)), step=0.01, format="%.2f")
            with c2:
                stake = st.number_input("Einsatz €", min_value=0.1, max_value=100000.0, value=float(max(bank_stake("go", bank), 0.1)), step=0.5, format="%.2f")
            book = st.text_input("Buchmacher (optional)", value="Betano")
            ok = st.form_submit_button("💾 Speichern", use_container_width=True, type="primary")
        if ok:
            data = store_get()
            data["bets"].append({
                "id": f"{fid}-{__import__('uuid').uuid4().hex[:8]}", "fid": fid, "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "home": home, "away": away, "hid": f["teams"]["home"]["id"], "league": f["league"].get("name", ""), "kickoff": f["fixture"].get("date", ""),
                "code": code, "label": labels[code], "q": q, "stake": stake, "book": book, "live": live, "minute": minute,
                "score_at": [gh, ga], "status": "offen", "result": None})
            if fid not in data["follow"]:
                data["follow"].append(fid)
            saved = store_save()
            st.success(f"Gespeichert: {labels[code]} @ {de(q)} · {de(stake)} €" + ("" if saved else " (nur bis zum App-Neustart – siehe Reiter 📒 Wetten)"))


@st.cache_data(ttl=300, show_spinner=False)
def fixture_by_id(fid):
    r = af_get("/fixtures", id=fid)
    return r[0] if r else None


def _goal_events(fx):
    ev = [e for e in (fx.get("events") or []) if e.get("type") == "Goal" and "missed" not in norm(e.get("detail", ""))]
    ev = [e for e in ev if ((e.get("time") or {}).get("elapsed") or 0) <= 90]   # nur reguläre Spielzeit
    return sorted(ev, key=lambda e: (((e.get("time") or {}).get("elapsed") or 0), ((e.get("time") or {}).get("extra") or 0)))


def evaluate_bet(b, fx):
    """-> ('gewonnen'|'verloren'|'zurück'|'offen', Text, ist_vorläufig)"""
    short = (fx.get("fixture", {}).get("status") or {}).get("short", "")
    final = short in ("FT", "AET", "PEN")
    if short in ("PST", "CANC", "ABD", "AWD", "WO"):
        return "zurück", f"Spiel {short} – Einsatz zurück", False
    sc = fx.get("score") or {}
    ft = sc.get("fulltime") or {}
    if final and ft.get("home") is not None:
        h, a = ft["home"], ft["away"]
    else:
        h, a = (fx.get("goals") or {}).get("home") or 0, (fx.get("goals") or {}).get("away") or 0
    ht = sc.get("halftime") or {}
    hth, hta = ht.get("home"), ht.get("away")
    ht_done = hth is not None and short not in ("1H", "NS")
    p = b["code"].split(":")
    kind = p[0]
    res = None
    if kind == "1X2":
        res = {"1": h > a, "X": h == a, "2": a > h}[p[1]]
    elif kind == "DC":
        res = {"1X": h >= a, "X2": a >= h, "12": h != a}[p[1]]
    elif kind == "OU":
        ln = float(p[2])
        if p[1] == "O" and h + a > ln:
            return "gewonnen", f"{h}:{a} – Über {de(ln, 1)} schon sicher", not final
        if p[1] == "U" and h + a > ln:
            return "verloren", f"{h}:{a} – Unter {de(ln, 1)} geplatzt", not final
        res = (h + a > ln) if p[1] == "O" else (h + a < ln)
    elif kind == "BTTS":
        both = h > 0 and a > 0
        if both:
            return ("gewonnen" if p[1] == "Y" else "verloren"), f"{h}:{a} – beide haben getroffen", not final
        res = (not both) if p[1] == "N" else False
    elif kind == "NG":
        n = sum(b.get("score_at") or [0, 0])
        goals = _goal_events(fx)
        if len(goals) > n:
            team = "1" if (goals[n].get("team") or {}).get("id") == b.get("hid") else "2"
            mn = (goals[n].get("time") or {}).get("elapsed")
            return ("gewonnen" if p[1] == team else "verloren"), f"nächstes Tor in Minute {mn} durch {'Heim' if team == '1' else 'Auswärts'}", False
        res = p[1] == "0"
    elif kind in ("HT1X2", "HTOU"):
        if hth is None:
            return "offen", "1. Halbzeit läuft noch", True
        if kind == "HT1X2":
            res = {"1": hth > hta, "X": hth == hta, "2": hta > hth}[p[1]]
        else:
            ln = float(p[2])
            res = (hth + hta > ln) if p[1] == "O" else (hth + hta < ln)
        return ("gewonnen" if res else "verloren"), f"Halbzeit {hth}:{hta}", not ht_done
    if final:
        return ("gewonnen" if res else "verloren"), f"Endstand {h}:{a}", False
    if short in ("NS", "TBD", ""):
        return "offen", "noch nicht angepfiffen", True
    el = (fx.get("fixture", {}).get("status") or {}).get("elapsed") or 0
    return "offen", f"läuft ({el}', {h}:{a}) – würde gerade {'gewinnen' if res else 'verlieren'}", True


# ---------------- CLV (Closing Line Value): deine Quote vs. Schlussquote vor Anpfiff ----------------
def _clv_group(code):
    """-> (Markt-Prüfer(name), {value_norm: code_teil}, gesuchter Wert) für Vorab-Quoten von API-Football."""
    p = code.split(":")
    k = p[0]
    if k == "1X2":
        return (lambda n: n == "match winner"), {"home": "1", "draw": "X", "away": "2"}, p[1]
    if k == "DC":
        return (lambda n: n == "double chance"), {"home/draw": "1X", "draw/away": "X2", "home/away": "12"}, p[1]
    if k == "BTTS":
        return (lambda n: n == "both teams score"), {"yes": "Y", "no": "N"}, p[1]
    if k == "OU":
        ln = p[2]
        return (lambda n: n == "goals over/under"), {f"over {ln}": "O", f"under {ln}": "U"}, p[1]
    if k == "HT1X2":
        return (lambda n: n == "first half winner"), {"home": "1", "draw": "X", "away": "2"}, p[1]
    if k == "HTOU":
        ln = p[2]
        return (lambda n: n == "goals over/under first half"), {f"over {ln}": "O", f"under {ln}": "U"}, p[1]
    return None


def closing_quote(books, code):
    """Schlussquote: Pinnacle (fair, ohne Marge) – sonst Median aller Buchmacher (fair). -> (quote_roh, quote_fair, quelle) oder None"""
    import statistics
    g = _clv_group(code)
    if not g or not books:
        return None
    is_mk, vmap, want = g
    rows = []
    for bk in books:
        for bet in bk.get("bets", []):
            if not is_mk(norm(bet.get("name", ""))):
                continue
            sel = {}
            for v in bet.get("values", []):
                key, q = vmap.get(norm(str(v.get("value", "")))), fnum(v.get("odd"))
                if key and q and q > 1:
                    sel[key] = q
            if want in sel and len(sel) == len(set(vmap.values())):
                s_ = sum(1 / q for q in sel.values())
                if 0.98 < s_ < 1.3:
                    rows.append((bk.get("name", ""), sel[want], (1 / sel[want]) / s_))
    if not rows:
        return None
    pin = [r_ for r_ in rows if "pinnacle" in norm(r_[0])]
    if pin:
        return pin[0][1], 1 / pin[0][2], "Pinnacle"
    return statistics.median(r_[1] for r_ in rows), 1 / statistics.median(r_[2] for r_ in rows), f"Schnitt {len(rows)} Buchmacher"


def update_clv(b, fx):
    """Vor Anpfiff immer den neuesten Vorab-Stand merken; nach Anpfiff ist der letzte Stand die Schlussquote."""
    if b.get("live") or b.get("close_manual"):
        return False
    short = (fx.get("fixture", {}).get("status") or {}).get("short", "")
    started = short not in ("NS", "TBD", "")
    if started and (b.get("close") or b.get("close_tried")):
        return False
    try:
        books = prematch_odds(b["fid"])
    except Exception:
        books = []
    cq = closing_quote(books, b["code"])
    if started:
        b["close_tried"] = True
    if not cq:
        return started
    b["close"], b["close_fair"], b["close_src"] = round(cq[0], 3), round(cq[1], 3), cq[2]
    return True


def clv_of(b):
    """CLV in %: deine Quote gegen die faire Schlussquote (ohne Marge)."""
    ref = b.get("close_fair") or b.get("close")
    return (b["q"] / ref - 1) * 100 if ref else None


def settle_open_bets():
    data = store_get()
    changed = False
    for b in data["bets"]:
        if b["status"] != "offen":
            continue
        try:
            fx = fixture_by_id(b["fid"])
        except Exception:
            continue
        if not fx:
            continue
        if update_clv(b, fx):
            changed = True
        stt, txt, prov = evaluate_bet(b, fx)
        b["now"] = txt
        if not prov and stt != "offen":
            b["status"], b["result"] = stt, txt
            b["settled"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            changed = True
    for b in data["bets"]:     # schon abgerechnet, aber Schlussquote fehlt noch (einmal versuchen)
        if b["status"] != "offen" and not b.get("live") and not b.get("close") and not b.get("close_tried") and not b.get("close_manual"):
            try:
                fx = fixture_by_id(b["fid"])
            except Exception:
                fx = None
            if fx and update_clv(b, fx):
                changed = True
    if changed:
        store_save()
    return changed


def _profit(b):
    return b["stake"] * (b["q"] - 1) if b["status"] == "gewonnen" else -b["stake"] if b["status"] == "verloren" else 0.0


def clv_chip(b):
    if b.get("live"):
        return '<div><span>CLV</span><b style="color:var(--mut)">nur vorab</b></div>'
    c = clv_of(b)
    if c is None:
        return '<div><span>CLV</span><b style="color:var(--mut)">wartet auf Schluss</b></div>'
    return f'<div><span>CLV</span><b style="color:{"var(--good)" if c > 0 else "var(--bad)"}">{"+" if c >= 0 else ""}{de(c, 1)} %</b></div>'


# ---------------- 🎯 Prognose-Protokoll: App-Prognosen speichern & mit echtem Ergebnis vergleichen ----------------
PROG_PATH = "prognosen.json"
PROG_CP = [30, 55, 65, 75]          # Messpunkte (Minute)
PROG_MAX = 4000


@st.cache_resource
def _prog_store():
    return {"data": {"recs": []}, "sha": None, "loaded": False, "dirty": 0, "last_save": 0.0, "err": None}


def prog_get():
    ps = _prog_store()
    if not ps["loaded"]:
        ps["loaded"] = True
        if GH_TOKEN and DATA_REPO:
            try:
                r = requests.get(f"https://api.github.com/repos/{DATA_REPO}/contents/{PROG_PATH}", headers=_gh_headers(), timeout=15)
                if r.status_code == 200:
                    import base64
                    js = r.json()
                    ps["data"] = json.loads(base64.b64decode(js["content"]).decode("utf-8"))
                    ps["data"].setdefault("recs", [])
                    ps["sha"] = js.get("sha")
                elif r.status_code != 404:
                    ps["err"] = f"GitHub {r.status_code}"
            except Exception as e:
                ps["err"] = str(e)
    return ps["data"]


def prog_save(force=False):
    import time as _t, base64
    ps = _prog_store()
    if not (GH_TOKEN and DATA_REPO) or not ps["dirty"]:
        return False
    if not force and _t.time() - ps["last_save"] < 240:      # höchstens alle 4 Min. speichern
        return False
    ps["data"]["recs"] = ps["data"]["recs"][-PROG_MAX:]
    body = {"message": f"Prognosen {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
            "content": base64.b64encode(json.dumps(ps["data"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")}
    if ps.get("sha"):
        body["sha"] = ps["sha"]
    try:
        r = requests.put(f"https://api.github.com/repos/{DATA_REPO}/contents/{PROG_PATH}", headers=_gh_headers(), json=body, timeout=20)
        if r.status_code in (200, 201):
            ps["sha"] = r.json().get("content", {}).get("sha")
            ps["dirty"], ps["last_save"], ps["err"] = 0, _t.time(), None
            return True
        if r.status_code == 409:
            ps["err"] = "Speicher-Konflikt – wird beim nächsten Mal neu geladen"
            ps["loaded"] = False
        else:
            ps["err"] = f"Speichern fehlgeschlagen: GitHub {r.status_code}"
    except Exception as e:
        ps["err"] = str(e)
    return False


def prog_log(rows):
    """Bei jedem Messpunkt (30/55/65/75') einmal pro Spiel die Prognose der App merken."""
    try:
        data = prog_get()
        have = {(x["fid"], x["cp"]) for x in data["recs"]}
        ps = _prog_store()
        for r in rows:
            if not r.get("has_stats"):
                continue
            mi, f, m = r["minute"], r["f"], r["m"]
            if f["fixture"]["status"].get("short") not in ("1H", "2H"):
                continue
            cp = next((c for c in PROG_CP if c <= mi < c + 10), None)
            if cp is None or (r["fid"], cp) in have:
                continue
            o = m["o"]
            g = r["gh"] + r["ga"]
            po25 = p_model(m, "Over/Under", "Over", "2.5") if g <= 2 else None
            data["recs"].append({
                "fid": r["fid"], "cp": cp, "min": mi, "t": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M"),
                "lg": f["league"].get("name", ""), "lid": f["league"].get("id"), "top": f["league"].get("id") in TOP_LIGEN,
                "h": f["teams"]["home"]["name"], "a": f["teams"]["away"]["name"], "gh": r["gh"], "ga": r["ga"],
                "p1": round(r["p1"], 4), "nh": round(r["nh"], 4), "na": round(r["na"], 4),
                "pH": round(o["pH"], 4), "pD": round(o["pD"], 4), "pA": round(o["pA"], 4),
                "po25": round(po25, 4) if po25 is not None else None, "tempo": round(m.get("tempo") or 1, 3), "st": "offen"})
            have.add((r["fid"], cp))
            ps["dirty"] += 1
        prog_save()
    except Exception:
        pass


def prog_settle(max_fix=60):
    """Offene Prognosen mit dem Endergebnis abgleichen (nach Abpfiff)."""
    data = prog_get()
    open_f = []
    now = datetime.now(timezone.utc)
    for x in data["recs"]:
        if x["st"] == "offen" and x["fid"] not in open_f:
            try:
                age = (now - datetime.strptime(x["t"], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)).total_seconds() / 60
            except Exception:
                age = 999
            if age >= 100 - (x["min"] or 0) * 0.9:       # frühestens ungefähr nach Abpfiff
                open_f.append(x["fid"])
    done = 0
    for fid in open_f[:max_fix]:
        try:
            fx = fixture_by_id(fid)
        except Exception:
            continue
        if not fx:
            continue
        short = (fx.get("fixture", {}).get("status") or {}).get("short", "")
        if short in ("PST", "CANC", "ABD", "AWD", "WO"):
            for x in data["recs"]:
                if x["fid"] == fid and x["st"] == "offen":
                    x["st"] = "ungültig"
            done += 1
            continue
        if short not in ("FT", "AET", "PEN"):
            continue
        ft = (fx.get("score") or {}).get("fulltime") or {}
        if ft.get("home") is None:
            continue
        H_, A_ = int(ft["home"]), int(ft["away"])
        goals = _goal_events(fx)
        hid = fx["teams"]["home"]["id"]
        for x in data["recs"]:
            if x["fid"] != fid or x["st"] != "offen":
                continue
            g0 = x["gh"] + x["ga"]
            x["ft"] = [H_, A_]
            x["goal"] = int(H_ + A_ > g0)
            nxt = None
            if x["goal"] and len(goals) > g0:
                tid = (goals[g0].get("team") or {}).get("id")
                if tid is not None:
                    nxt = "h" if tid == hid else "a"
            x["next"] = nxt
            x["o25"] = int(H_ + A_ >= 3) if x.get("po25") is not None else None
            x["res"] = "H" if H_ > A_ else "A" if A_ > H_ else "D"
            x["st"] = "fertig"
            _prog_store()["dirty"] += 1
        done += 1
    if done:
        prog_save(force=True)
    return done


def _calib_rows(pairs, width=0.1, min_n=5):
    """pairs = [(vorhersage 0..1, eingetroffen 0/1)] -> Tabellen-Zeilen je 10-%-Bereich"""
    out = []
    for i in range(int(1 / width)):
        lo, hi = i * width, (i + 1) * width
        b = [(p, y) for p, y in pairs if lo <= p < hi or (hi >= 1 and p == 1)]
        if len(b) < min_n:
            continue
        ap = sum(p for p, _ in b) / len(b)
        ay = sum(y for _, y in b) / len(b)
        out.append((lo, hi, len(b), ap, ay))
    return out


def _calib_html(title, pairs, expl):
    if not pairs:
        return f'<div class="wr-card"><b>{H(title)}</b><p class="wr-small" style="margin:4px 0 0">Noch keine fertigen Spiele.</p></div>'
    n = len(pairs)
    ap = sum(p for p, _ in pairs) / n
    ay = sum(y for _, y in pairs) / n
    brier = sum((p - y) ** 2 for p, y in pairs) / n
    rows = ""
    for lo, hi, k, bp, by in _calib_rows(pairs):
        d = (by - bp) * 100
        v = ("✅ passt" if abs(d) <= 5 else ("⚠️ " if abs(d) <= 10 else "❌ ") + ("App zu sicher" if d < 0 else "App zu vorsichtig"))
        col = "var(--good)" if abs(d) <= 5 else "#B07800" if abs(d) <= 10 else "var(--bad)"
        rows += (f'<div style="display:grid;grid-template-columns:76px 46px 1fr 1fr;gap:6px;padding:6px 0;border-top:1px solid var(--line);font-size:.9rem">'
                 f'<b>{int(lo * 100)}–{int(hi * 100)} %</b><span class="wr-small">{k}×</span>'
                 f'<span>App {de(bp * 100, 0)} % → echt <b>{de(by * 100, 0)} %</b></span><b style="color:{col};text-align:right">{v}</b></div>')
    if not rows:
        rows = '<p class="wr-small" style="margin:6px 0 0">Für die Tabelle braucht es mind. 5 Spiele pro Bereich.</p>'
    d = (ay - ap) * 100
    return (f'<div class="wr-card"><b>{H(title)}</b> <span class="wr-small">· {n} Prognosen</span>'
            f'<div class="wr-small" style="margin:4px 0 6px">{H(expl)}</div>'
            f'<div class="wr-chips" style="grid-template-columns:repeat(2,1fr)"><div><span>App im Schnitt</span><b>{de(ap * 100, 0)} %</b></div><div><span>Wirklich</span><b>{de(ay * 100, 0)} %</b></div>'
            f'<div><span>Abweichung</span><b style="color:{"var(--good)" if abs(d) <= 4 else "var(--bad)"}">{("+" if d >= 0 else "") + de(d, 1)} %</b></div>'
            f'<div><span>Brier</span><b>{de(brier, 3)}</b></div></div>{rows}</div>')


def accuracy_tab():
    data = prog_get()
    ps = _prog_store()
    if not (GH_TOKEN and DATA_REPO):
        st.markdown('<div class="wr-status bad">⚠️ Ohne <b>GITHUB_TOKEN</b> + <b>DATA_REPO</b> gehen die Prognosen beim App-Neustart verloren. '
                    'Für echte Auswertung (viele Spiele über Tage) den privaten Daten-Speicher einrichten.</div>', unsafe_allow_html=True)
    elif ps.get("err"):
        st.markdown(f'<div class="wr-status bad">Speicher-Problem: {H(ps["err"])}</div>', unsafe_allow_html=True)
    if st.button("🔄 Ergebnisse abgleichen", key="prog_settle", use_container_width=True):
        fixture_by_id.clear()
    with st.spinner("Gleiche beendete Spiele ab …"):
        prog_settle()
    recs = data["recs"]
    fin = [x for x in recs if x["st"] == "fertig"]
    n_open = sum(1 for x in recs if x["st"] == "offen")
    st.markdown(f'<div class="wr-card"><div class="wr-chips" style="grid-template-columns:repeat(2,1fr)"><div><span>Gespeichert</span><b>{len(recs)}</b></div>'
                f'<div><span>Ausgewertet</span><b>{len(fin)}</b></div><div><span>Warten auf Abpfiff</span><b>{n_open}</b></div>'
                f'<div><span>Spiele</span><b>{len({x["fid"] for x in fin})}</b></div></div>'
                '<p class="wr-small" style="margin:6px 0 0">Die App merkt sich automatisch ihre Prognose in Minute 30, 55, 65 und 75 – '
                'immer wenn die Live-Übersicht offen ist (auch ohne Wette). Nach Abpfiff wird verglichen. Aussagekräftig ab ca. 100 ausgewerteten Prognosen.</p></div>',
                unsafe_allow_html=True)
    if not fin:
        return
    c1, c2 = st.columns(2)
    with c1:
        cp_sel = st.selectbox("Minute", ["Alle", "30'", "55'", "65'", "75'"], key="acc_cp")
    with c2:
        lg_sel = st.selectbox("Ligen", ["Alle", "Nur Top-Ligen", "Ohne Top-Ligen"], key="acc_lg")
    sel = [x for x in fin if (cp_sel == "Alle" or x["cp"] == int(cp_sel[:-1]))
           and (lg_sel == "Alle" or (x.get("top") if lg_sel == "Nur Top-Ligen" else not x.get("top")))]
    if not sel:
        st.info("Keine Prognosen für diese Auswahl.")
        return
    html = _calib_html("⚽ Fällt noch ein Tor?", [(x["p1"], x["goal"]) for x in sel],
                       "Wie oft ist wirklich noch ein Tor gefallen, wenn die App X % gesagt hat?")
    ng = [(max(x["nh"], x["na"]) / (x["nh"] + x["na"]), int(x["next"] == ("h" if x["nh"] >= x["na"] else "a")))
          for x in sel if x.get("next") and (x["nh"] + x["na"]) > 0]
    html += _calib_html("🎯 Nächstes Tor (Favorit der App)", ng, "Nur Spiele, in denen noch ein Tor fiel: Hat das Team getroffen, das die App vorne sah?")
    o25 = [(x["po25"], x["o25"]) for x in sel if x.get("po25") is not None and x.get("o25") is not None]
    html += _calib_html("📈 Über 2,5 Tore", o25, "Nur Messpunkte, an denen Über 2,5 noch offen war.")
    fav = []
    for x in sel:
        pr = {"H": x["pH"], "D": x["pD"], "A": x["pA"]}
        k = max(pr, key=pr.get)
        fav.append((pr[k], int(x.get("res") == k)))
    html += _calib_html("🏆 Endergebnis (wahrscheinlichster Ausgang)", fav, "Ist der Ausgang eingetreten, den die App am wahrscheinlichsten fand?")
    st.markdown(html, unsafe_allow_html=True)
    # pro Minute: Tor-Prognose
    by_cp = ""
    for cp in PROG_CP:
        b = [x for x in fin if x["cp"] == cp and (lg_sel == "Alle" or (x.get("top") if lg_sel == "Nur Top-Ligen" else not x.get("top")))]
        if len(b) >= 5:
            ap = sum(x["p1"] for x in b) / len(b)
            ay = sum(x["goal"] for x in b) / len(b)
            by_cp += f'<div style="display:flex;justify-content:space-between;padding:5px 0;border-top:1px solid var(--line)"><b>{cp}\'</b><span>App {de(ap * 100, 0)} % · echt <b>{de(ay * 100, 0)} %</b> · {len(b)}×</span></div>'
    if by_cp:
        st.markdown(f'<div class="wr-card"><b>⏱️ „Noch ein Tor“ je Minute</b>{by_cp}</div>', unsafe_allow_html=True)
    st.markdown('<p class="wr-small"><b>So liest du es:</b> ✅ = App liegt höchstens 5 % daneben · ⚠️ 5–10 % · ❌ mehr als 10 %. '
                '„App zu sicher“ = es trat seltener ein als vorhergesagt. Brier = Gesamtfehler (kleiner ist besser, 0,25 = Münzwurf). '
                'Schick mir nach 1–2 Wochen einen Screenshot, dann justiere ich das Modell nach.</p>', unsafe_allow_html=True)
    csv = "Datum;Liga;Heim;Gast;Minute;Stand;Noch Tor %;Nächstes Heim %;Nächstes Gast %;Über2,5 %;Endstand;Tor gefallen;Nächstes\n" + "\n".join(
        f'{x["t"][:10]};{x["lg"]};{x["h"]};{x["a"]};{x["cp"]};{x["gh"]}:{x["ga"]};{de(x["p1"] * 100, 0)};{de(x["nh"] * 100, 0)};{de(x["na"] * 100, 0)};'
        f'{de(x["po25"] * 100, 0) if x.get("po25") is not None else ""};{x["ft"][0]}:{x["ft"][1]};{x["goal"]};{x.get("next") or ""}' for x in fin)
    st.download_button("⬇️ Prognosen als CSV", csv.encode("utf-8-sig"), "prognosen.csv", "text/csv", use_container_width=True)


# ---------------- 🧪 Testlauf: Tipps automatisch als Papier-Wetten mitschreiben (ohne echtes Geld) ----------------
TEST_PATH = "testlauf.json"


@st.cache_resource
def _test_store():
    return {"data": {"bets": [], "target": 40, "start": 10.0, "active": True}, "sha": None, "loaded": False, "dirty": 0, "last_save": 0.0, "err": None}


def test_get():
    ts = _test_store()
    if not ts["loaded"]:
        ts["loaded"] = True
        if GH_TOKEN and DATA_REPO:
            try:
                r = requests.get(f"https://api.github.com/repos/{DATA_REPO}/contents/{TEST_PATH}", headers=_gh_headers(), timeout=15)
                if r.status_code == 200:
                    import base64
                    js = r.json()
                    d = json.loads(base64.b64decode(js["content"]).decode("utf-8"))
                    ts["data"].update(d)
                    ts["sha"] = js.get("sha")
            except Exception as e:
                ts["err"] = str(e)
    return ts["data"]


def test_save(force=False):
    import time as _t, base64
    ts = _test_store()
    if not (GH_TOKEN and DATA_REPO) or not ts["dirty"]:
        return False
    if not force and _t.time() - ts["last_save"] < 120:
        return False
    body = {"message": f"Testlauf {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
            "content": base64.b64encode(json.dumps(ts["data"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")}
    if ts.get("sha"):
        body["sha"] = ts["sha"]
    try:
        r = requests.put(f"https://api.github.com/repos/{DATA_REPO}/contents/{TEST_PATH}", headers=_gh_headers(), json=body, timeout=20)
        if r.status_code in (200, 201):
            ts["sha"] = r.json().get("content", {}).get("sha")
            ts["dirty"], ts["last_save"], ts["err"] = 0, _t.time(), None
            return True
        ts["err"] = f"GitHub {r.status_code}"
        if r.status_code == 409:
            ts["loaded"] = False
    except Exception as e:
        ts["err"] = str(e)
    return False


def bot_balance(d):
    """Kontostand des Test-Bots: Start + Gewinne/Verluste − offene Einsätze."""
    bal = float(d.get("start", 10.0))
    for b in d["bets"]:
        stake = b.get("stake") or 0
        if b["status"] == "gewonnen":
            bal += stake * (b["q"] - 1)
        elif b["status"] in ("verloren", "offen"):
            bal -= stake
    return bal


def bot_today(d):
    today = berlin_now().strftime("%Y-%m-%d")
    def loc(b):
        try:
            return datetime.fromisoformat(b["t"]).astimezone(berlin_now().tzinfo).strftime("%Y-%m-%d")
        except Exception:
            return ""
    tb = [b for b in d["bets"] if loc(b) == today]
    streak = 0
    for b in sorted(tb, key=lambda x: x["t"]):
        if b["status"] == "verloren":
            streak += 1
        elif b["status"] == "gewonnen":
            streak = 0
    return tb, streak


def test_log(tips):
    """Jeder angezeigte Tipp wird einmal pro Spiel als Papier-Wette gespeichert (bis das Ziel erreicht ist)."""
    d = test_get()
    if not d.get("active", True):
        return
    have = {b["fid"] for b in d["bets"]}
    tb, streak = bot_today(d)
    for r, c in tips:
        if len(d["bets"]) >= d.get("target", 40):
            break
        if r["fid"] in have:
            continue
        if len(tb) >= int(d.get("max_day", 3)) or streak >= 3:      # Regeln: max. 3 Wetten/Tag, Stopp nach 3 Verlusten
            break
        bal = bot_balance(d)
        stake = round(max(float(d.get("min_stake", 1.0)), bal * float(d.get("pct", 2.0)) / 100), 2)   # Buchmacher-Mindesteinsatz
        if bal < stake:
            break
        f = r["f"]
        d["bets"].append({"fid": r["fid"], "t": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "home": f["teams"]["home"]["name"], "away": f["teams"]["away"]["name"], "hid": f["teams"]["home"]["id"],
                          "league": f["league"].get("name", ""), "code": c["code"], "label": c["lab"], "q": round(c["q"], 2),
                          "p": round(c["p_st"], 4), "v": round(c["v"], 2), "gap": round(c["gap"], 1) if c.get("gap") is not None else None,
                          "minute": r["minute"], "score_at": [r["gh"], r["ga"]], "ng2": bool(c.get("ng2")), "live": True, "status": "offen", "result": None,
                          "stake": stake, "mkt": bool(c.get("mkt"))})
        have.add(r["fid"])
        tb.append(d["bets"][-1])
        _test_store()["dirty"] += 1
    test_save()


def test_settle():
    d = test_get()
    n = 0
    for b in d["bets"]:
        if b["status"] != "offen":
            continue
        try:
            fx = fixture_by_id(b["fid"])
        except Exception:
            continue
        if not fx:
            continue
        stt, txt, prov = evaluate_bet(b, fx)
        if b["code"].startswith("NG:") and b.get("ng2") and not prov and stt == "verloren" and "nächstes Tor" not in txt:
            stt, txt = "zurück", txt + " – kein Tor mehr, Einsatz zurück (2-Weg-Markt)"
        b["now"] = txt
        if not prov and stt != "offen":
            b["status"], b["result"] = stt, txt
            n += 1
            _test_store()["dirty"] += 1
    if n:
        test_save(force=True)
    return n


def _sim(bets, start, mode, val):
    """Bankroll-Verlauf: mode 'flat' (fester Einsatz in €) oder 'pct' (Prozent der aktuellen Bankroll)."""
    bank, peak, dd, curve = start, start, 0.0, [start]
    for b in bets:
        stake = min(bank, val if mode == "flat" else bank * val / 100)
        if stake <= 0:
            break
        if b["status"] == "gewonnen":
            bank += stake * (b["q"] - 1)
        elif b["status"] == "verloren":
            bank -= stake
        peak = max(peak, bank)
        dd = max(dd, (peak - bank) / peak * 100 if peak else 0)
        curve.append(bank)
    return bank, dd, curve


def bot_table(bets):
    """Tabelle aller Bot-Wetten: worauf, Quote, Einsatz, Ergebnis, Gewinn/Verlust."""
    if not bets:
        return '<div class="wr-card"><b>📋 Bot-Wetten</b><p class="wr-small" style="margin:4px 0 0">Noch keine Wette – der Bot wartet auf den ersten Tipp.</p></div>'
    tz = berlin_now().tzinfo
    rows = ""
    for b in reversed(bets):
        try:
            t = datetime.fromisoformat(b["t"]).astimezone(tz).strftime("%d.%m. %H:%M")
        except Exception:
            t = ""
        stake = b.get("stake") or 0
        stt = b["status"]
        if stt == "gewonnen":
            pl, ic, col = stake * (b["q"] - 1), "✅", "var(--good)"
        elif stt == "verloren":
            pl, ic, col = -stake, "❌", "var(--bad)"
        elif stt == "zurück":
            pl, ic, col = 0.0, "↩️", "var(--mut)"
        else:
            pl, ic, col = None, "⏳", "var(--mut)"
        rows += (f'<tr><td><b>{H(b["label"])}</b>{" 📌" if b.get("mkt") else ""}<br>'
                 f'<span class="wr-small">{H(b["home"])} – {H(b["away"])} · {b["minute"]}\' · {b["score_at"][0]}:{b["score_at"][1]} · {t}</span></td>'
                 f'<td style="text-align:right;white-space:nowrap"><b>{de(b["q"])}</b></td>'
                 f'<td style="text-align:right;white-space:nowrap">{de(stake)} €</td>'
                 f'<td style="text-align:right;white-space:nowrap;color:{col};font-weight:700" title="{H(b.get("result") or b.get("now") or "")}">'
                 f'{ic} {"" if pl is None else ("+" if pl > 0 else "") + de(pl) + " €"}</td></tr>')
    return ('<div class="wr-card"><b>📋 Bot-Wetten</b>'
            '<div style="margin-top:6px"><table style="width:100%;border-collapse:collapse;font-size:.86rem">'
            '<thead><tr style="text-align:left;color:var(--mut);font-size:.7rem;text-transform:uppercase;letter-spacing:.04em">'
            '<th>Wette / Spiel</th><th style="text-align:right">Quote</th><th style="text-align:right">Einsatz</th>'
            '<th style="text-align:right">Ergebnis</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
            '<p class="wr-small" style="margin:6px 0 0">✅ gewonnen · ❌ verloren · ↩️ Einsatz zurück · ⏳ läuft noch · 📌 = Markt-Tipp (ohne Statistik)</p></div>')


def test_tab():
    d = test_get()
    ts = _test_store()
    if not (GH_TOKEN and DATA_REPO):
        st.markdown('<div class="wr-status warn">Ohne <b>GITHUB_TOKEN</b> + <b>DATA_REPO</b> geht der Testlauf beim App-Neustart verloren '
                    '(Streamlit schläft nach einiger Zeit ohne Nutzung ein).</div>', unsafe_allow_html=True)
    with st.expander("⚙️ Bot-Einstellungen", expanded=not d["bets"]):
        c1, c2 = st.columns(2)
        with c1:
            d["start"] = float(st.number_input("Startgeld €", 1.0, 10000.0, float(d.get("start", 10.0)), 5.0, key="tl_start"))
            d["pct"] = float(st.number_input("Einsatz % vom Konto", 1.0, 20.0, float(d.get("pct", 2.0)), 1.0, key="tl_pct"))
        with c2:
            d["target"] = int(st.number_input("Ziel: Wetten", 10, 300, int(d.get("target", 40)), 10, key="tl_target"))
            d["max_day"] = int(st.number_input("Max. Wetten pro Tag", 1, 20, int(d.get("max_day", 3)), 1, key="tl_maxday"))
        d["min_stake"] = float(st.number_input("Mindesteinsatz € (wie beim Buchmacher)", 0.1, 100.0, float(d.get("min_stake", 1.0)), 0.5, key="tl_min"))
        d["active"] = st.toggle("🤖 Bot aktiv", value=bool(d.get("active", True)), key="tl_active")
    if st.button("🔄 Ergebnisse abgleichen", key="tl_settle", use_container_width=True):
        fixture_by_id.clear()
    with st.spinner("Gleiche beendete Spiele ab …"):
        test_settle()
    bal = bot_balance(d)
    open_st = sum(b.get("stake") or 0 for b in d["bets"] if b["status"] == "offen")
    tb, streak = bot_today(d)
    start_ = float(d.get("start", 10.0))
    total = bal + open_st
    diff = total - start_
    state = ("⏸️ pausiert" if not d.get("active", True) else "💸 Konto leer" if bal < float(d.get("min_stake", 1.0)) else "🛑 Stopp für heute (3 Verluste)" if streak >= 3 else
             "✅ Tageslimit erreicht" if len(tb) >= d.get("max_day", 3) else "🟢 sucht Tipps")
    # Verlauf
    pts, run = [start_], start_
    for b in [x for x in d["bets"] if x["status"] in ("gewonnen", "verloren", "zurück")]:
        st_ = b.get("stake") or 0
        run += st_ * (b["q"] - 1) if b["status"] == "gewonnen" else -st_ if b["status"] == "verloren" else 0
        pts.append(run)
    spark = ""
    if len(pts) > 1:
        lo, hi = min(pts + [start_]), max(pts + [start_])
        rng = (hi - lo) or 1
        W, Hh = 300, 60
        xy = " ".join(f"{i / (len(pts) - 1) * W:.1f},{Hh - (v - lo) / rng * Hh:.1f}" for i, v in enumerate(pts))
        y0 = Hh - (start_ - lo) / rng * Hh
        spark = (f'<svg viewBox="0 0 {W} {Hh}" width="100%" height="60" style="margin-top:8px"><line x1="0" y1="{y0:.1f}" x2="{W}" y2="{y0:.1f}" '
                 f'stroke="#ffffff55" stroke-dasharray="3 3"/><polyline points="{xy}" fill="none" stroke="{"#4ADE80" if run >= start_ else "#F87171"}" stroke-width="2.5"/></svg>')
    st.markdown(f'<div class="ap-head" style="display:block"><div style="display:flex;justify-content:space-between;align-items:baseline">'
                f'<div><div class="s" style="margin:0">🤖 Test-Bot · Kontostand</div><div class="t" style="font-size:2.2rem">{de(total)} €</div></div>'
                f'<div class="r"><b style="color:{"#4ADE80" if diff >= 0 else "#F87171"}">{("+" if diff >= 0 else "") + de(diff)} €</b>Start {de(start_)} €</div></div>'
                f'<div class="s">{state} · heute {len(tb)}/{d.get("max_day", 3)} Wetten · offen {de(open_st)} € · Einsatz {de(d.get("pct", 2.0), 0)} % vom Konto, mind. {de(d.get("min_stake", 1.0))} €</div>{spark}</div>',
                unsafe_allow_html=True)
    bets = d["bets"]
    done = [b for b in bets if b["status"] in ("gewonnen", "verloren", "zurück")]
    won = sum(1 for b in done if b["status"] == "gewonnen")
    lost = sum(1 for b in done if b["status"] == "verloren")
    rate = won / (won + lost) * 100 if won + lost else 0
    prog = len(bets) / max(1, d["target"])
    st.markdown(f'<div class="wr-card"><b>🤖 Fortschritt: {len(bets)} / {d["target"]} Wetten</b>'
                f'<div class="wr-bar" style="margin:8px 0"><i style="width:{min(prog, 1) * 100:.0f}%;background:var(--acc)"></i></div>'
                f'<div class="wr-chips" style="grid-template-columns:repeat(2,1fr)"><div><span>Aufgegangen</span><b style="color:var(--good)">{won}</b></div>'
                f'<div><span>Verloren</span><b style="color:var(--bad)">{lost}</b></div><div><span>Trefferquote</span><b>{de(rate, 0)} %</b></div>'
                f'<div><span>Noch offen</span><b>{len(bets) - len(done)}</b></div></div>'
                '<p class="wr-small" style="margin:6px 0 0">Der Bot setzt jeden Tipp aus „🎯 Tipps“ automatisch – mit Spielgeld, nicht bei einem echten Buchmacher. '
                'Regeln: 1 Wette pro Spiel · Einsatz % vom aktuellen Konto, mindestens 1 € · max. Wetten pro Tag · Stopp nach 3 Verlusten am Tag. '
                'Läuft nur, solange die App offen ist (am besten „Auto alle 2 Min.“ an). Nach Abpfiff wird ausgewertet.</p></div>', unsafe_allow_html=True)
    table_html = bot_table(bets)
    if not done:
        st.markdown(table_html, unsafe_allow_html=True)
        return
    avg_q = sum(b["q"] for b in done if b["status"] != "zurück") / max(1, won + lost)
    need = 100 / avg_q if avg_q else 0
    start = d["start"]
    strat = [("Fester Einsatz 1 €", "flat", 1.0), ("2 % der Bankroll", "pct", 2.0), ("5 % der Bankroll", "pct", 5.0), ("10 % der Bankroll", "pct", 10.0)]
    res = [(n_, *_sim(done, start, m_, v_)) for n_, m_, v_ in strat]
    rows = "".join(f'<div style="display:grid;grid-template-columns:1fr auto auto;gap:10px;padding:6px 0;border-top:1px solid var(--line)">'
                   f'<b>{H(n_)}</b><span>{de(start)} € → <b style="color:{"var(--good)" if fb >= start else "var(--bad)"}">{de(fb)} €</b></span>'
                   f'<span class="wr-small">max. Minus {de(dd, 0)} %</span></div>' for n_, fb, dd, _ in res)
    roi = sum((b["q"] - 1) if b["status"] == "gewonnen" else -1 if b["status"] == "verloren" else 0 for b in done) / max(1, won + lost) * 100
    st.markdown(f'<div class="wr-card"><b>💶 Andere Einsatz-Strategien mit denselben Wetten</b> <span class="wr-small">· Ø Quote {de(avg_q)} · nötig zum Plus: {de(need, 0)} % Treffer · '
                f'Rendite pro Wette {("+" if roi >= 0 else "") + de(roi, 1)} %</span>{rows}</div>', unsafe_allow_html=True)
    # Aufschlüsselung für die Strategie
    def brk(keyf, title):
        g = {}
        for b in done:
            if b["status"] == "zurück":
                continue
            g.setdefault(keyf(b), []).append(b)
        out = ""
        for k, lst in sorted(g.items(), key=lambda x: -len(x[1])):
            w = sum(1 for b in lst if b["status"] == "gewonnen")
            r_ = sum((b["q"] - 1) if b["status"] == "gewonnen" else -1 for b in lst) / len(lst) * 100
            out += (f'<div style="display:flex;justify-content:space-between;padding:4px 0;border-top:1px solid var(--line)"><span>{H(k)}</span>'
                    f'<span>{w}/{len(lst)} · <b style="color:{"var(--good)" if r_ >= 0 else "var(--bad)"}">{("+" if r_ >= 0 else "") + de(r_, 0)} %</b></span></div>')
        return f'<div class="wr-card"><b>{title}</b>{out}</div>' if out else ""
    mk_name = lambda b: {"1X2": "Sieg/Unentschieden", "OU": "Über/Unter", "NG": "Nächstes Tor"}.get(b["code"].split(":")[0], b["code"])
    band = lambda b: "1,70–1,89" if b["q"] < 1.9 else "1,90–2,19" if b["q"] < 2.2 else "2,20–2,50"
    vband = lambda b: "Value 5–10 %" if b["v"] < 10 else "Value 10–20 %" if b["v"] < 20 else "Value über 20 %"
    st.markdown(brk(mk_name, "Nach Markt") + brk(band, "Nach Quote") + brk(vband, "Nach Value"), unsafe_allow_html=True)
    # Strategie-Vorschlag
    if won + lost >= 30 and roi > 0:
        best = max(res[:3], key=lambda x: x[1] - x[2] * start / 100)
        txt = (f'✅ <b>Nach {won + lost} Wetten im Plus.</b> Vorschlag: <b>{H(best[0])}</b>, nur die Märkte/Quoten mit positiver Rendite oben behalten, '
               'max. 3 Wetten am Tag, Stopp nach 3 Verlusten. Erst nach 100+ Wetten mit echtem Geld und kleinem Einsatz starten.')
        cls = "good"
    elif won + lost >= 30:
        txt = (f'❌ <b>Nach {won + lost} Wetten im Minus.</b> So nicht mit echtem Geld spielen. Schick mir einen Screenshot dieser Seite – '
               'dann stelle ich die Regeln (Quote, Value, Abstand, Minute) nach.')
        cls = "bad"
    else:
        txt = f'⏳ Noch zu wenig Daten ({won + lost} ausgewertet). Aussagekräftig ab ca. 30–40 Wetten – danach entsteht hier ein Strategie-Vorschlag.'
        cls = "warn"
    st.markdown(f'<div class="wr-status {cls}">{txt}</div>', unsafe_allow_html=True)
    st.markdown(table_html, unsafe_allow_html=True)
    if st.button("🗑️ Bot zurücksetzen (neu mit Startgeld)", key="tl_reset"):
        d["bets"] = []
        ts["dirty"] += 1
        test_save(force=True)
        st.rerun()


def bets_tab(bank):
    data = store_get()
    ms = _mem_store()
    if not (GH_TOKEN and DATA_REPO):
        st.markdown('<div class="wr-status bad">⚠️ Wetten und Sterne werden gerade nur bis zum nächsten App-Neustart gespeichert. '
                    'Für dauerhaftes Speichern: <b>GITHUB_TOKEN</b> und <b>DATA_REPO</b> in den Secrets eintragen (Anleitung im Chat).</div>', unsafe_allow_html=True)
    elif ms.get("err"):
        st.markdown(f'<div class="wr-status bad">Speicher-Problem: {H(ms["err"])}</div>', unsafe_allow_html=True)
    bets = data["bets"]
    if bets and st.button("🔄 Ergebnisse prüfen", key="bets_refresh", use_container_width=True):
        fixture_by_id.clear()
    if any(b["status"] == "offen" for b in bets):
        with st.spinner("Prüfe offene Wetten …"):
            settle_open_bets()
    done = [b for b in bets if b["status"] in ("gewonnen", "verloren")]
    won = sum(1 for b in done if b["status"] == "gewonnen")
    profit = sum(_profit(b) for b in bets)
    staked = sum(b["stake"] for b in done)
    hit = won / len(done) * 100 if done else 0
    roi = profit / staked * 100 if staked else 0
    clvs = [clv_of(b) for b in bets if clv_of(b) is not None]
    clv_avg = sum(clvs) / len(clvs) if clvs else None
    beat = sum(1 for c in clvs if c > 0)
    st.markdown('<div class="wr-card"><div class="wr-kpis">'
                f'<div><span>Wetten</span><b>{len(bets)}</b></div>'
                f'<div><span>Treffer</span><b>{won}/{len(done)} ({de(hit, 0)} %)</b></div>'
                f'<div><span>Gewinn</span><b style="color:{"var(--good)" if profit >= 0 else "var(--bad)"}">{"+" if profit >= 0 else ""}{de(profit)} €</b></div>'
                f'<div><span>Rendite (ROI)</span><b>{"+" if roi >= 0 else ""}{de(roi, 1)} %</b></div>'
                f'<div><span>CLV Ø</span><b style="color:{"var(--mut)" if clv_avg is None else "var(--good)" if clv_avg > 0 else "var(--bad)"}">'
                f'{"–" if clv_avg is None else ("+" if clv_avg >= 0 else "") + de(clv_avg, 1) + " %"}</b></div>'
                f'<div><span>Schluss geschlagen</span><b>{f"{beat}/{len(clvs)} ({de(beat / len(clvs) * 100, 0)} %)" if clvs else "–"}</b></div>'
                '</div><p class="wr-small" style="margin:6px 0 0">Ziel laut Plan: ca. 60 % Treffer. Aussagekräftig erst ab ca. 50 Wetten. '
                '<b>CLV</b> = deine Quote gegen die faire Schlussquote kurz vor Anpfiff (Pinnacle ohne Marge, sonst Schnitt aller Buchmacher). '
                'Liegt dein CLV Ø auf Dauer über 0 und schlägst du den Schluss in mehr als 55 % der Fälle, hast du echten Vorteil – auch wenn du gerade Pech hast. '
                'Automatisch für Vorab-Wetten; bei Live-Wetten gibt es keine echte Schlussquote.</p></div>', unsafe_allow_html=True)
    # verfolgte Spiele
    fol = data["follow"]
    if fol:
        names = []
        for fid in fol:
            info = data["follow_info"].get(str(fid)) or next(({"home": b["home"], "away": b["away"]} for b in bets if b["fid"] == fid), None)
            names.append((fid, f'{info["home"]} – {info["away"]}' if info else f"Spiel {fid}"))
        st.markdown('<div class="wr-h2">⭐ Verfolgte Spiele</div>', unsafe_allow_html=True)
        for fid, nm in names:
            c1, c2 = st.columns([3, 1])
            c1.markdown(f'<p style="margin:8px 0">⭐ {H(nm)}</p>', unsafe_allow_html=True)
            if c2.button("Entfernen", key=f"unf_{fid}"):
                data["follow"] = [x for x in data["follow"] if x != fid]
                data["follow_info"].pop(str(fid), None)
                store_save()
                st.rerun()
    if not bets:
        st.markdown('<div class="wr-card"><b>Noch keine Wetten gespeichert.</b><p class="wr-small">Spiel öffnen → „💾 Wette speichern“. '
                    'Die App prüft danach automatisch, ob die Wette aufgegangen ist.</p></div>', unsafe_allow_html=True)
        return
    icon = {"offen": "⏳", "gewonnen": "✅", "verloren": "❌", "zurück": "↩️"}
    lvl = {"offen": "small", "gewonnen": "go", "verloren": "no", "zurück": "small"}
    for sec, sel in (("⏳ Offen", [b for b in bets if b["status"] == "offen"]), ("Abgerechnet", [b for b in bets if b["status"] != "offen"])):
        if not sel:
            continue
        st.markdown(f'<div class="wr-h2">{sec} ({len(sel)})</div>', unsafe_allow_html=True)
        for b in sorted(sel, key=lambda b: b["created"], reverse=True):
            pr = _profit(b)
            when = (b.get("kickoff") or "")[:16].replace("T", " ")
            st.markdown(
                f'<div class="wr-tip {lvl[b["status"]]}"><h4><span class="wr-amp {lvl[b["status"]]}">{icon[b["status"]]} {b["status"]}</span>'
                f'{H(b["home"])} – {H(b["away"])}: <b>{H(b["label"])}</b></h4>'
                f'<div class="wr-q">{de(b["q"])}<small>{H(b.get("book") or "Quote")}</small></div>'
                '<div class="wr-chips">'
                f'<div><span>Einsatz</span><b>{de(b["stake"])} €</b></div>'
                f'<div><span>{"Gewinn" if b["status"] != "offen" else "Möglicher Gewinn"}</span><b>{("+" if pr >= 0 else "") + de(pr) if b["status"] != "offen" else "+" + de(b["stake"] * (b["q"] - 1))} €</b></div>'
                f'<div><span>Gesetzt</span><b>{"live " + str(b.get("minute")) + chr(39) if b.get("live") else "vorab"}</b></div>'
                + clv_chip(b) + '</div>'
                f'<div class="wr-small" style="grid-column:1/-1">{H(b.get("result") or b.get("now") or "")} · {H(b.get("league", ""))} · {H(when)}'
                + (f' · Schluss {de(b["close"])} ({H(b.get("close_src", ""))}{", fair " + de(b["close_fair"]) if b.get("close_fair") else ""})' if b.get("close") else "")
                + '</div></div>',
                unsafe_allow_html=True)
            if not b.get("live"):
                with st.expander("Schlussquote selbst eintragen", expanded=False):
                    with st.form(key=f"clv_f_{b['id']}"):
                        cq = st.number_input("Quote kurz vor Anpfiff (z. B. bei Betano)", min_value=1.01, max_value=100.0,
                                             value=min(max(float(b.get("close") or b["q"]), 1.01), 100.0), step=0.01, format="%.2f")
                        if st.form_submit_button("Speichern", use_container_width=True):
                            b["close"], b["close_fair"], b["close_src"], b["close_manual"] = cq, None, "selbst eingetragen", True
                            store_save()
                            st.rerun()
            if st.button("🗑️ Löschen", key=f"del_{b['id']}"):
                data["bets"] = [x for x in data["bets"] if x["id"] != b["id"]]
                store_save()
                st.rerun()
    csv = "Datum;Spiel;Wette;Quote;Einsatz;Status;Gewinn;Schlussquote;CLV %;Ergebnis\n" + "\n".join(
        f'{b["created"][:10]};{b["home"]} - {b["away"]};{b["label"]};{de(b["q"])};{de(b["stake"])};{b["status"]};{de(_profit(b))};'
        f'{de(b["close"]) if b.get("close") else ""};{de(clv_of(b), 1) if clv_of(b) is not None else ""};{b.get("result") or ""}' for b in bets)
    st.download_button("⬇️ Als Tabelle (CSV) herunterladen", csv.encode("utf-8-sig"), file_name="wetten.csv", mime="text/csv", use_container_width=True)


ui()
