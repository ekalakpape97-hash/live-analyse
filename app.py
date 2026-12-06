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


AF_KEY = secret("APIFOOTBALL_KEY")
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


def af_get(path, **params):
    r = requests.get(AF + path, params=params, headers={"x-apisports-key": AF_KEY}, timeout=20)
    r.raise_for_status()
    js = r.json()
    if js.get("errors"):
        raise RuntimeError(f"API-Football: {js['errors']}")
    st.session_state["af_left"] = r.headers.get("x-ratelimit-requests-remaining", "?")
    return js.get("response", [])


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
def ui():
    st.title("⚽ Live-Analyse")
    if PASSWORT and st.session_state.get("ok") is not True:
        pw = st.text_input("Passwort", type="password")
        if pw == PASSWORT:
            st.session_state["ok"] = True
            st.rerun()
        st.stop()
    if not AF_KEY:
        st.error("APIFOOTBALL_KEY fehlt – in den Secrets eintragen.")
        st.stop()

    with st.sidebar:
        bank = st.number_input("Bankroll €", min_value=10.0, value=100.0, step=10.0)
        st.caption(f"Setzen = {de(bank_stake('go', bank))} € · Nur klein = {de(bank_stake('small', bank))} €")
        st.markdown("**Deine Regeln**  \nQuote 1,40–1,75 · Marge ≤ 7 % · Minute 55–80 · Value ≥ 5 % · max. 3 Wetten/Tag · Stopp nach 3 Verlusten · keine Kombis")
        st.caption(f"API-Football übrig heute: {st.session_state.get('af_left', '?')}" + (f" · Odds API: {st.session_state.get('odds_left', '?')}" if ODDS_KEY else ""))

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
        st.info("Gerade kein passendes Live-Spiel.")
        st.stop()
    # Spiele im Zielfenster zuerst
    fx.sort(key=lambda f: (0 if MIN_FROM <= (f["fixture"]["status"].get("elapsed") or 0) <= MIN_TO else 1, f["league"]["name"]))
    labels = [f"{f['teams']['home']['name']} {f['goals']['home']}:{f['goals']['away']} {f['teams']['away']['name']} · {f['fixture']['status'].get('elapsed') or 0}' · {f['league']['name']}" for f in fx]
    i = st.selectbox(f"{len(fx)} Live-Spiele (Minute 55–80 zuerst)", range(len(fx)), format_func=lambda k: labels[k])
    f = fx[i]
    fid, minute = f["fixture"]["id"], int(f["fixture"]["status"].get("elapsed") or 0)
    gh, ga = int(f["goals"]["home"] or 0), int(f["goals"]["away"] or 0)
    home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]

    if not st.button("🔎 Analysieren", type="primary", use_container_width=True):
        st.caption("Jede Analyse braucht 2 Abfragen (Statistik + Quoten). Gratis: 100 am Tag.")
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

    st.header(f"{home} {gh}:{ga} {away}")
    st.caption(f"{f['league']['country']} · {f['league']['name']} · Minute {minute}")
    c1, c2, c3 = st.columns(3)
    c1.metric("Noch ein Tor", f"{de((1 - m['p0']) * 100, 0)} %")
    c2.metric("Erw. Resttore", de(m["lam"]))
    c3.metric("Tempo", f"{de(m['tempo'])}×")
    c1, c2, c3 = st.columns(3)
    c1.metric(f"Nächstes Tor {home[:12]}", f"{de(m['lh'] / m['lam'] * (1 - m['p0']) * 100 if m['lam'] else 0, 0)} %")
    c2.metric(f"Nächstes Tor {away[:12]}", f"{de(m['la'] / m['lam'] * (1 - m['p0']) * 100 if m['lam'] else 0, 0)} %")
    c3.metric("Endstand 1 / X / 2", f"{de(m['o']['pH'] * 100, 0)}/{de(m['o']['pD'] * 100, 0)}/{de(m['o']['pA'] * 100, 0)}")

    with st.expander("Live-Statistik"):
        keys = ["Ball Possession", "Total Shots", "Shots on Goal", "expected_goals", "Corner Kicks", "Dangerous Attacks", "Yellow Cards", "Red Cards"]
        de_names = {"Ball Possession": "Ballbesitz %", "Total Shots": "Schüsse", "Shots on Goal": "Schüsse aufs Tor", "expected_goals": "xG", "Corner Kicks": "Ecken",
                    "Dangerous Attacks": "Gefährl. Angriffe", "Yellow Cards": "Gelb", "Red Cards": "Rot"}
        rows = [{"": de_names[k], home: S["home"].get(k), away: S["away"].get(k)} for k in keys if S["home"].get(k) is not None or S["away"].get(k) is not None]
        st.table(rows) if rows else st.write("Keine Statistik für dieses Spiel.")
        if m["notes"]:
            st.caption(" · ".join(m["notes"]))

    tips = analyse(od, m, minute, pin)
    if not od:
        st.warning("Für dieses Spiel gibt es gerade keine Live-Quoten (Markt gesperrt oder Liga nicht abgedeckt). Die Statistik oben gilt trotzdem.")
        st.stop()
    good = [t for t in tips if t["lvl"] != "no"]
    st.subheader("Rangliste")
    if not good:
        st.error("Kein Tipp erfüllt deine Regeln – auslassen.")
    for k, t in enumerate(good[:8], 1):
        icon = "🟢 SETZEN" if t["lvl"] == "go" else "🟡 NUR KLEIN"
        with st.container(border=True):
            st.markdown(f"**{k}. {icon}** — {t['markt']}: **{t['auswahl']}** @ **{de(t['q'])}**")
            a, b, c, d = st.columns(4)
            a.metric("Statistik", f"{de(t['p_model'] * 100, 0)} %" if t["p_model"] is not None else "–")
            b.metric("Markt", f"{de(t['p_market'] * 100, 0)} %")
            c.metric("Marge", f"{de(t['margin'], 1)} %" if t["margin"] is not None else "–")
            d.metric("Value", f"{'+' if (t['value'] or 0) >= 0 else ''}{de(t['value'], 1)} %" if t["value"] is not None else "–")
            st.caption(f"Einsatz **{de(bank_stake(t['lvl'], bank))} €** · faire Quote {de(1 / (t['p_model'] or t['p_market']))}"
                       + (f" · ⚠️ {'; '.join(t['why_bad'])}" if t["why_bad"] else "") + (f" · ✅ {'; '.join(t['why_good'])}" if t["why_good"] else ""))
    no = [t for t in tips if t["lvl"] == "no"]
    if no:
        with st.expander(f"{len(no)}× Finger weg"):
            for t in no:
                st.write(f"🔴 {t['markt']}: {t['auswahl']} @ {de(t['q'])} — {'; '.join(t['why_bad'])}")
    st.caption("Quote vor dem Setzen in deiner App prüfen. Die Statistik-Chance ist ein Modell, keine Garantie. Wetten ab 18.")


ui()
