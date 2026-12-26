#!/usr/bin/env python3
"""value_radar.py - sucht einmal am Tag Value Bets bei deinen Wettanbietern.

Ablauf:
  1. Quoten holen (The Odds API): deine Anbieter und die Vergleichsmaerkte.
  2. Faire Chance aus den Vergleichsmaerkten rechnen. Es zaehlt die
     vorsichtigste, also muessen alle Vergleichsmaerkte den Value bestaetigen.
  3. Value nach Steuer, Mindestquote und Einsatz rechnen.
  4. Beendete Wetten im Wettbuch (Spielgeld) abrechnen.
  5. Seite _site/index.html, wettbuch.json und status.json schreiben.

Braucht nur Python und die Umgebungsvariable ODDS_API_KEY.
Endet mit Fehlercode 1, wenn eine Abfrage scheitert. Die Seite wird trotzdem
geschrieben und nennt den Fehler.
"""

import html
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- Einstellungen

# Deine Anbieter. steuer = was nach Abzug vom Gewinn uebrig bleibt.
# 1.0 = Anbieter zahlt die Wettsteuer selbst, 0.947 = 5,3 % gehen ab.
ANBIETER = {
    "tipico_de": ("Tipico", 1.0),
    "bwin_de": ("bwin", 1.0),
    "betano_de": ("Betano", 0.947),
}
# Liefert der Quotendienst nicht, deshalb nur mit Mindestquote auf der Seite.
NUR_MINDESTQUOTE = {"bet-at-home": 0.947}

VERGLEICH = {
    "betfair_ex_eu": "Betfair",
    "smarkets": "Smarkets",
    "matchbook": "Matchbook",
    "pinnacle": "Pinnacle",
}

# Reihenfolge = Vorrang, wenn das Tagesbudget nicht fuer alle reicht.
# Champions League und Pokale fehlen absichtlich: Der Dienst meldet dort das
# Ergebnis nach Verlaengerung, gewettet wird aber auf 90 Minuten.
LIGEN = [
    ("soccer_germany_bundesliga", "Bundesliga", "Fußball"),
    ("soccer_epl", "Premier League", "Fußball"),
    ("handball_germany_bundesliga", "Handball-Bundesliga", "Handball"),
    ("basketball_nba", "NBA", "Basketball"),
    ("icehockey_nhl", "NHL", "Eishockey"),
    ("tennis_*", "", "Tennis"),  # alle gerade laufenden ATP-/WTA-Turniere
    ("soccer_germany_bundesliga2", "2. Bundesliga", "Fußball"),
    ("soccer_spain_la_liga", "La Liga", "Fußball"),
    ("soccer_italy_serie_a", "Serie A", "Fußball"),
    ("soccer_france_ligue_one", "Ligue 1", "Fußball"),
    ("americanfootball_nfl", "NFL", "Football"),
    ("soccer_germany_liga3", "3. Liga", "Fußball"),
    ("soccer_efl_champ", "Championship", "Fußball"),
    ("basketball_euroleague", "EuroLeague", "Basketball"),
]

# Fuer diese Turniere liefert der Dienst keine Ergebnisse (Stand 26.12.2026).
TENNIS_OHNE_ERGEBNIS = {
    "tennis_atp_" + t for t in (
        "aus_open_singles barcelona_open dubai french_open finals hamburg_open "
        "halle_open indian_wells italian_open madrid_open miami_open "
        "monte_carlo_masters munich paris_masters qatar_open "
        "queens_club_champ wimbledon").split()
} | {
    "tennis_wta_" + t for t in (
        "aus_open_singles bad_homburg_open charleston_open dubai finals "
        "french_open german_open indian_wells italian_open madrid_open "
        "miami_open qatar_open queens_club_champ strasbourg stuttgart_open "
        "wimbledon").split()
}

# 500 Gratis-Credits im Monat: 16 pro Tag x 31 Tage = 496.
BUDGET_PRO_LAUF = 16
BUDGET_QUOTEN = 12          # der Rest bleibt fuer Ergebnisse (2 pro Liga)

FENSTER_STUNDEN = 48        # nur Spiele, die in dieser Zeit beginnen
MIN_VALUE = 0.03            # ab 3 % Value nach Steuer
MAX_VALUE = 0.15            # darueber ist meist die Quote veraltet
MIN_QUOTE = 1.40
MIN_VERGLEICH = 2           # so viele Vergleichsmaerkte muessen da sein
VERGLEICH_SUMME = (0.98, 1.08)  # sonst ist der Vergleichsmarkt zu duenn

KELLY_TEIL = 0.25           # Viertel-Kelly
MAX_EINSATZ = 0.02          # hoechstens 2 % der Kasse pro Wette
STARTKASSE = 1000.0         # Spielgeld

ABRECHNEN_NACH_STUNDEN = 4
ERGEBNIS_FRIST_TAGE = 3     # aelter liefert der Dienst nicht

ORDNER = Path(__file__).resolve().parent
WETTBUCH = ORDNER / "wettbuch.json"
STATUS = ORDNER / "status.json"
SEITE = ORDNER / "_site" / "index.html"
BASIS = "https://api.the-odds-api.com/v4/sports"
BERLIN = ZoneInfo("Europe/Berlin")


# ---------------------------------------------------------------- Quotendienst

class Dienst:
    """Ruft The Odds API ab und zaehlt die verbrauchten Credits mit."""

    def __init__(self, schluessel):
        self.schluessel = schluessel
        self.verbraucht = 0
        self.uebrig = None

    def hole(self, pfad, **parameter):
        frage = urllib.parse.urlencode({"apiKey": self.schluessel, **parameter})
        try:
            with urllib.request.urlopen(f"{BASIS}{pfad}?{frage}", timeout=30) as antwort:
                self.verbraucht += int(antwort.headers.get("x-requests-last") or 0)
                self.uebrig = antwort.headers.get("x-requests-remaining", self.uebrig)
                return json.load(antwort)
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            try:
                text = json.loads(text).get("message", text)
            except (ValueError, AttributeError):
                pass
            # Ohne "from e": die Adresse mit dem Schluessel soll nie ins Protokoll.
            raise RuntimeError(f"Quotendienst meldet {e.code}: {text[:200]}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise RuntimeError(f"Quotendienst nicht erreichbar: {e}") from None


def zeit(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def aktive_ligen(dienst):
    """Ligen aus LIGEN, die gerade laufen. Diese Abfrage kostet nichts."""
    aktiv = {s["key"]: s["title"] for s in dienst.hole("/") if s["active"]}
    ergebnis = []
    for schluessel, name, sport in LIGEN:
        if schluessel == "tennis_*":
            ergebnis += [(k, t, sport) for k, t in sorted(aktiv.items())
                         if k.startswith(("tennis_atp_", "tennis_wta_"))]
        elif schluessel in aktiv:
            ergebnis.append((schluessel, name, sport))
    return ergebnis


# ---------------------------------------------------------------- Rechnen

def siegquoten(spiel):
    """{anbieter: {ausgang: quote}}. Lay-Quoten (h2h_lay) bleiben draussen."""
    return {
        b["key"]: {o["name"]: float(o["price"]) for o in markt["outcomes"]}
        for b in spiel["bookmakers"]
        for markt in b["markets"] if markt["key"] == "h2h"
    }


def faire_chancen(quoten):
    """Chancen ohne Marge: (1 / Quote) geteilt durch die Summe aller 1 / Quote.
    None, wenn der Markt zu duenn ist."""
    summe = sum(1 / q for q in quoten.values())
    if not VERGLEICH_SUMME[0] <= summe <= VERGLEICH_SUMME[1]:
        return None
    return {ausgang: 1 / q / summe for ausgang, q in quoten.items()}


def vergleichsquellen(alle, quoten):
    """{vergleichsmarkt: faire Chancen} mit genau denselben Ausgaengen wie quoten.
    So wird nie Eishockey mit Remis gegen Eishockey ohne Remis verglichen."""
    return {k: c for k in VERGLEICH
            if k in alle and set(alle[k]) == set(quoten) and (c := faire_chancen(alle[k]))}


def vergleichbar(spiel):
    alle = siegquoten(spiel)
    return any(k in alle and len(vergleichsquellen(alle, alle[k])) >= MIN_VERGLEICH
               for k in ANBIETER)


def bewerte(spiel, liga, sport):
    """Bester Tipp des Spiels bei deinen Anbietern, sonst None."""
    alle = siegquoten(spiel)
    bester = None
    for key, (name, steuer) in ANBIETER.items():
        quoten = alle.get(key, {})
        quellen = vergleichsquellen(alle, quoten)
        if len(quellen) < MIN_VERGLEICH:
            continue
        for ausgang, quote in quoten.items():
            vorsichtig = min(quellen, key=lambda k: quellen[k][ausgang])
            chance = quellen[vorsichtig][ausgang]
            value = quote * steuer * chance - 1
            if value < MIN_VALUE or quote < MIN_QUOTE:
                continue
            if bester and value <= bester["value"]:
                continue
            netto = quote * steuer
            bester = {
                "id": spiel["id"], "liga_key": spiel["sport_key"], "liga": liga,
                "sport": sport, "heim": spiel["home_team"], "gast": spiel["away_team"],
                "beginn": spiel["commence_time"], "ausgang": ausgang,
                "anbieter": name, "quote": quote, "steuer": steuer,
                "chance": chance, "value": value,
                "kelly": value / (netto - 1),
                "anteil": min(value / (netto - 1) * KELLY_TEIL, MAX_EINSATZ),
                "massstab": vorsichtig,
                "massstab_quoten": alle[vorsichtig],
                "remis_moeglich": "Draw" in quoten,
                "vergleich": {VERGLEICH[k]: quellen[k][ausgang] for k in quellen},
                "eigene_quoten": {n: alle[k][ausgang] for k, (n, _) in ANBIETER.items()
                                  if frozenset(alle.get(k, {})) == frozenset(quoten)},
            }
    return bester


def spaetere_chance(spiel, ausgang):
    """Mittlere faire Chance aller Vergleichsmaerkte, fuer den Quoten-Check."""
    alle = siegquoten(spiel)
    werte = [c[ausgang] for k in VERGLEICH if k in alle
             and (c := faire_chancen(alle[k])) and ausgang in c]
    return sum(werte) / len(werte) if werte else None


# ---------------------------------------------------------------- Wettbuch

def kasse(wetten):
    """Verfuegbares Spielgeld: offene Einsaetze sind schon abgezogen."""
    return STARTKASSE + sum(w["gewinn"] if w["status"] != "offen" else -w["einsatz"]
                            for w in wetten)


def schon_gewettet(wetten, tipp):
    """Eine Wette pro Spiel, auch wenn der Beginn um bis zu 3 Tage rutscht."""
    for w in wetten:
        if w["id"] == tipp["id"]:
            return True
        if {w["heim"], w["gast"]} == {tipp["heim"], tipp["gast"]} and \
                abs(zeit(w["beginn"]) - zeit(tipp["beginn"])) <= timedelta(days=3):
            return True
    return False


def trage_ein(wetten, tipps, jetzt):
    neu = 0
    for t in tipps:
        if schon_gewettet(wetten, t):
            continue
        wetten.append({k: t[k] for k in (
            "id", "liga_key", "liga", "sport", "heim", "gast", "beginn", "ausgang",
            "remis_moeglich", "anbieter", "quote", "steuer", "chance", "value")} | {
            "einsatz": round(kasse(wetten) * t["anteil"], 2),
            "gesetzt": jetzt.isoformat(timespec="seconds"),
            "spaetere_chance": None, "status": "offen", "gewinn": None,
        })
        neu += 1
    return neu


def rechne_ab(wette, ergebnis):
    """Traegt gewonnen, verloren oder erstattet ein."""
    punkte = {s["name"]: float(s["score"]) for s in ergebnis["scores"]}
    heim, gast = punkte[wette["heim"]], punkte[wette["gast"]]
    if heim == gast:
        sieger = "Draw"
    else:
        sieger = wette["heim"] if heim > gast else wette["gast"]
    if wette["ausgang"] == sieger:
        wette["status"] = "gewonnen"
        wette["gewinn"] = round(wette["einsatz"] * (wette["quote"] * wette["steuer"] - 1), 2)
    elif sieger == "Draw" and not wette["remis_moeglich"]:
        wette["status"], wette["gewinn"] = "erstattet", 0.0
    else:
        wette["status"], wette["gewinn"] = "verloren", -wette["einsatz"]


def rechne_offene_ab(dienst, wetten, jetzt, fehler):
    faellig = {}
    for w in wetten:
        if w["status"] != "offen":
            continue
        alter = jetzt - zeit(w["beginn"])
        if alter > timedelta(days=ERGEBNIS_FRIST_TAGE):
            w["status"], w["gewinn"] = "ohne Ergebnis", 0.0
        elif alter > timedelta(hours=ABRECHNEN_NACH_STUNDEN) \
                and w["liga_key"] not in TENNIS_OHNE_ERGEBNIS:
            faellig.setdefault(w["liga_key"], []).append(w)

    # Aelteste zuerst, weil deren Ergebnis als erstes verfaellt.
    for liga, offene in sorted(faellig.items(), key=lambda x: min(w["beginn"] for w in x[1])):
        if dienst.verbraucht + 2 > BUDGET_PRO_LAUF:
            break
        try:
            ergebnisse = {e["id"]: e for e in dienst.hole(f"/{liga}/scores/", daysFrom=3)}
        except RuntimeError as e:
            fehler.append(f"Ergebnisse {offene[0]['liga']}: {e}")
            continue
        for w in offene:
            e = ergebnisse.get(w["id"])
            if e and e["completed"] and e["scores"]:
                rechne_ab(w, e)


# ---------------------------------------------------------------- Seite

# Jede Sportart hat ihre feste Farbe: (Flaeche, Schrift darauf).
FARBEN = {
    "Fußball": ("#0E6A22", "#fff"),
    "Handball": ("#CD287B", "#fff"),
    "Basketball": ("#E87D33", "#152238"),
    "Eishockey": ("#1C97FA", "#152238"),
    "Tennis": ("#7030CC", "#fff"),
    "Football": ("#45CAB8", "#152238"),
}


def zahl(x, stellen=2):
    return f"{x:,.{stellen}f}".replace(",", " ").replace(".", ",").replace(" ", ".")


def prozent(x, stellen=1, vorzeichen=False):
    return ("+" if vorzeichen and x > 0 else "") + zahl(x * 100, stellen).replace("-", "−") + " %"


def euro(x, vorzeichen=False):
    return ("+" if vorzeichen and x > 0 else "") + zahl(x).replace("-", "−") + " €"


def wann(text):
    t = zeit(text).astimezone(BERLIN)
    return f"{'Mo Di Mi Do Fr Sa So'.split()[t.weekday()]} {t:%d.%m.}, {t:%H:%M}"


def tippname(t):
    return "Unentschieden" if t["ausgang"] == "Draw" else f"Sieg {t['ausgang']}"


def mindestquote(chance, steuer):
    return (1 + MIN_VALUE) / (chance * steuer)


def punkt(sport):
    return f'<i class="punkt" style="background:{FARBEN[sport][0]}"></i>'


def rechenweg(t):
    """Liste aus (Name, Rechnung, Ergebnis)."""
    q = t["massstab_quoten"]
    summe = sum(1 / x for x in q.values())
    netto = t["quote"] * t["steuer"]
    steuerfrei = t["steuer"] == 1
    mal = "" if steuerfrei else f" × {zahl(t['steuer'], 3)} (Steuer)"
    durch = "" if steuerfrei else f" ÷ {zahl(t['steuer'], 3)}"
    viertel = t["kelly"] * KELLY_TEIL
    deckel = "" if viertel <= MAX_EINSATZ else f", höchstens {prozent(MAX_EINSATZ, 0)}"
    schritte = [
        (f"Summe bei {VERGLEICH[t['massstab']]}", " + ".join(f"1 ÷ {zahl(x)}" for x in q.values()),
         zahl(summe, 4)),
        ("Faire Chance", f"(1 ÷ {zahl(q[t['ausgang']])}) ÷ {zahl(summe, 4)}", prozent(t["chance"], 2)),
        ("Faire Quote", f"1 ÷ {zahl(t['chance'], 4)}", zahl(1 / t["chance"])),
        ("Value", f"{zahl(t['quote'])}{mal} × {zahl(t['chance'], 4)} − 1", prozent(t["value"], 1, True)),
        ("Mindestquote", f"{zahl(1 + MIN_VALUE)} ÷ {zahl(t['chance'], 4)}{durch}",
         zahl(mindestquote(t["chance"], t["steuer"]))),
        ("Volles Kelly", f"{zahl(t['value'], 4)} ÷ ({zahl(netto, 3)} − 1)", prozent(t["kelly"], 2)),
        ("Einsatz (Viertel-Kelly)", f"{prozent(t['kelly'], 2)} ÷ 4{deckel}", prozent(t["anteil"], 2)),
    ]
    return "".join(f"<li><span>{a}</span><b>{c}</b><small>{b}</small></li>" for a, b, c in schritte)


def quotenleiste(t):
    fair, ab, quote = 1 / t["chance"], mindestquote(t["chance"], t["steuer"]), t["quote"]
    links, rechts = fair * 0.92, max(quote, ab) * 1.04
    def pos(x):
        return f"{(x - links) / (rechts - links) * 100:.1f}%"
    return (f'<div class="leiste" role="img" aria-label="Faire Quote {zahl(fair)}, Mindestquote '
            f'{zahl(ab)}, angeboten {zahl(quote)}">'
            f'<i class="gut" style="left:{pos(ab)}"></i>'
            f'<b style="left:{pos(fair)}"><span class="links">fair {zahl(fair)}</span></b>'
            f'<b style="left:{pos(ab)}"><span>ab {zahl(ab)}</span></b>'
            f'<b class="jetzt" style="left:{pos(quote)}"></b></div>')


def karte(t):
    e = html.escape
    flaeche, schrift = FARBEN[t["sport"]]
    teams = "".join(
        f'<span class="{"tipp" if t["ausgang"] in (team, "Draw") else "gegner"}">{e(team)}</span>'
        for team in (t["heim"], t["gast"]))
    andere = ""
    for name, steuer in [*((n, s) for n, s in ANBIETER.values()), *NUR_MINDESTQUOTE.items()]:
        if name == t["anbieter"]:
            continue
        ab, q = mindestquote(t["chance"], steuer), t["eigene_quoten"].get(name)
        if q:
            urteil = "reicht" if q >= ab else "zu niedrig"
            stand = f'<b class="{"ja" if q >= ab else "nein"}">{zahl(q)} {urteil}</b>'
        else:
            stand = "<b>selbst nachsehen</b>" if name in NUR_MINDESTQUOTE else "<b>keine Quote</b>"
        andere += f"<li><span>{e(name)}</span>{stand}<small>spielbar ab {zahl(ab)}</small></li>"
    quellen = ", ".join(f"{e(n)} {prozent(c)}" for n, c in t["vergleich"].items())
    return f"""<article class="karte" style="--sport:{flaeche};--auf:{schrift}" data-beginn="{e(t['beginn'])}">
<header><p><span>{e(t['liga'])}</span><time>{wann(t['beginn'])}</time></p>
<h2>{teams}</h2></header>
<div class="naht"></div>
<div class="abriss">
<p class="los" hidden>Läuft schon, nicht mehr spielen</p>
<p class="wette">{e(tippname(t))}</p>
<dl class="werte"><div><dt>Anbieter</dt><dd>{e(t['anbieter'])}</dd></div>
<div><dt>Quote</dt><dd>{zahl(t['quote'])}</dd></div>
<div><dt>Einsatz</dt><dd data-anteil="{t['anteil']:.6f}">{prozent(t['anteil'], 2)}</dd></div></dl>
<p class="ab">Nur spielen, solange {e(t['anbieter'])} mindestens <b>{zahl(mindestquote(t['chance'], t['steuer']))}</b> zeigt.</p>
<details><summary>Warum diese Wette?</summary>
<p>Fair wäre die Quote {zahl(1 / t['chance'])}. {e(t['anbieter'])} zahlt {zahl(t['quote'])}. Das sind
{prozent(t['value'], 1, True)} Value{"" if t['steuer'] == 1 else " nach Steuer"}.</p>
{quotenleiste(t)}
<p>Chance laut Vergleichsmärkten: {quellen}. Gerechnet wird mit der niedrigsten.</p>
<ul class="paare">{rechenweg(t)}</ul></details>
<details><summary>Deine anderen Anbieter</summary><ul class="paare">{andere}</ul></details>
</div></article>"""


def kurve(fertig):
    """Spielgeld nach jeder abgerechneten Wette als Linie."""
    stand, punkte = STARTKASSE, [("Start", STARTKASSE)]
    for w in fertig:
        stand += w["gewinn"]
        punkte.append((f"{zeit(w['beginn']).astimezone(BERLIN):%d.%m.}", stand))
    werte = [p[1] for p in punkte]
    unten, oben = min(werte), max(werte)
    luft = max((oben - unten) * 0.12, 1)
    unten, oben = unten - luft, oben + luft
    xy = [(6 + i * 308 / (len(punkte) - 1), 110 - (w - unten) / (oben - unten) * 104)
          for i, w in enumerate(werte)]
    daten = html.escape(json.dumps([[round(x, 1), round(y, 1), d, euro(w)]
                                    for (x, y), (d, w) in zip(xy, punkte)], ensure_ascii=False))
    return (f'<div class="kurve" data-punkte="{daten}"><p class="lupe">Start {zahl(STARTKASSE, 0)} €</p>'
            f'<svg viewBox="0 0 320 116" role="img" aria-label="Verlauf des Spielgelds von '
            f'{euro(werte[0])} bis {euro(werte[-1])}">'
            f'<line x1="6" x2="314" y1="{xy[0][1]:.1f}" y2="{xy[0][1]:.1f}" class="null"/>'
            f'<polyline points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in xy)}"/>'
            f'<circle cx="{xy[-1][0]:.1f}" cy="{xy[-1][1]:.1f}" r="5"/></svg></div>')


def bilanz(wetten):
    if not wetten:
        return ("<p>Noch leer. Jede gefundene Value Bet wird hier automatisch mit Spielgeld "
                "eingetragen und nach dem Spiel abgerechnet.</p>")
    fertig = sorted((w for w in wetten if w["status"] in ("gewonnen", "verloren")),
                    key=lambda w: w["beginn"])
    offen = [w for w in wetten if w["status"] == "offen"]
    plus = sum(w["gewinn"] for w in fertig)
    teile = [f'<p class="stand">{euro(STARTKASSE + plus)}</p>'
             f'<p>{euro(plus, True)} seit dem Start mit {zahl(STARTKASSE, 0)} €']
    if offen:
        teile.append(f", {len(offen)}&nbsp;{'Wette' if len(offen) == 1 else 'Wetten'} mit "
                     f"{euro(sum(w['einsatz'] for w in offen))} noch offen")
    teile.append(".</p>")
    if len(fertig) >= 2:
        teile.append(kurve(fertig))
    if fertig:
        zeilen = ""
        for sport in [s for s in FARBEN if any(w["sport"] == s for w in fertig)]:
            g = [w for w in fertig if w["sport"] == sport]
            gewinn = sum(w["gewinn"] for w in g)
            zeilen += (f"<li><span>{punkt(sport)}{sport}</span>"
                       f'<b class="{"ja" if gewinn > 0 else "nein"}">{euro(gewinn, True)}</b>'
                       f"<small>{sum(w['status'] == 'gewonnen' for w in g)} von {len(g)} gewonnen, "
                       f"Rendite {prozent(gewinn / sum(w['einsatz'] for w in g), 1, True)}</small></li>")
        teile.append(f'<ul class="paare">{zeilen}</ul>')

    geprueft = [w["quote"] * w["steuer"] * w["spaetere_chance"] - 1
                for w in wetten if w["spaetere_chance"]]
    if geprueft:
        teile.append(f"<p><b>Quoten-Check:</b> Am Folgetag war der Vorteil im Schnitt noch "
                     f"{prozent(sum(geprueft) / len(geprueft), 1, True)} (nachgeprüfte Wetten: "
                     f"{len(geprueft)}). Bleibt der Wert über viele Wetten klar über null, "
                     "findet das Tool echten Value.</p>")
    letzte = "".join(
        f"<li><span>{punkt(w['sport'])}{html.escape(tippname(w))}</span>"
        f'<b class="{ {"gewonnen": "ja", "verloren": "nein"}.get(w["status"], "") }">'
        + (euro(w["gewinn"], True) if w["status"] in ("gewonnen", "verloren") else w["status"])
        + f"</b><small>{wann(w['beginn'])}, {html.escape(w['heim'])} – {html.escape(w['gast'])}, "
          f"{zahl(w['quote'])} bei {html.escape(w['anbieter'])}</small></li>"
        for w in sorted(wetten, key=lambda w: w["beginn"], reverse=True)[:20])
    teile.append(f'<details><summary>Letzte Wetten</summary><ul class="paare">{letzte}</ul></details>')
    return "".join(teile)


VORLAGE = """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#E6ECF4">
<title>Value Radar</title>
<style>
@@SCHRIFT@@
:root{--grund:#E6ECF4;--flaeche:#fff;--text:#152238;--leise:#55627A;--linie:#D5DDE9;--gut:#0B6B3A;--schlecht:#A81E45;
--gross:"Saira Condensed","Avenir Next Condensed",sans-serif-condensed,sans-serif}
*{box-sizing:border-box}
body{margin:0;background:var(--grund);color:var(--text);
font:17px/1.5 -apple-system,"Segoe UI",Roboto,system-ui,sans-serif;-webkit-text-size-adjust:100%}
main{max-width:560px;margin:0 auto;padding:22px 16px 48px}
p{margin:0 0 12px}
b{font-weight:650}
h1{font:700 clamp(40px,12vw,56px)/1 var(--gross);margin:0 0 12px;text-wrap:balance}
.kopf{display:flex;justify-content:space-between;color:var(--leise);font-size:15px;margin-bottom:14px}
.kopf b{color:var(--text)}
.budget{line-height:2.4}
.budget input{width:92px;height:44px;margin:0 4px;font:700 24px var(--gross);color:var(--text);text-align:center;
background:var(--flaeche);border:2px solid var(--text);border-radius:8px}
:focus-visible{outline:3px solid #1C97FA;outline-offset:2px}

.karte{margin:22px 0;filter:drop-shadow(0 6px 14px rgb(21 34 56/.13))}
.karte header{background:var(--sport);color:var(--auf);border-radius:18px 18px 0 0;padding:16px 20px 8px}
.karte header p{display:flex;justify-content:space-between;gap:12px;margin:0 0 10px;font-size:15px;font-weight:600}
.karte time{white-space:nowrap}
.karte h2{margin:0;font:700 35px/1.12 var(--gross)}
.karte h2 span{display:block;overflow-wrap:anywhere}
.karte .gegner{font-size:27px;opacity:.86}
.naht{height:22px;background:linear-gradient(var(--sport) 50%,var(--flaeche) 50%);
-webkit-mask:radial-gradient(circle at 0 50%,#0000 10.5px,#000 11px) left/51% 100% no-repeat,
radial-gradient(circle at 100% 50%,#0000 10.5px,#000 11px) right/51% 100% no-repeat;
mask:radial-gradient(circle at 0 50%,#0000 10.5px,#000 11px) left/51% 100% no-repeat,
radial-gradient(circle at 100% 50%,#0000 10.5px,#000 11px) right/51% 100% no-repeat}
.abriss{background:var(--flaeche);border-radius:0 0 18px 18px;padding:4px 20px 8px}
.wette{font-size:21px;font-weight:650;line-height:1.3;margin-bottom:10px;overflow-wrap:anywhere}
.werte{display:grid;grid-template-columns:repeat(3,auto);justify-content:space-between;gap:8px;margin:0 0 14px}
.werte dt{color:var(--leise);font-size:15px}
.werte dd{margin:0;font:700 34px/1.1 var(--gross);white-space:nowrap}
.ab{background:var(--grund);border-radius:8px;padding:10px 14px;margin-bottom:8px}
.ab b{font:700 22px/1 var(--gross)}
.los{color:var(--schlecht);font-weight:650;margin-bottom:6px}
.vorbei header,.vorbei .naht{filter:grayscale(1)}
.vorbei .werte,.vorbei .ab{opacity:.55}

details{border-top:1px solid var(--linie)}
summary{display:flex;justify-content:space-between;align-items:center;min-height:50px;cursor:pointer;font-weight:600;
list-style:none}
summary::-webkit-details-marker{display:none}
summary::after{content:"";width:9px;height:9px;margin-right:5px;border:solid var(--leise);border-width:0 2.5px 2.5px 0;
transform:rotate(45deg);transition:transform .15s}
details[open]>summary::after{transform:rotate(225deg)}
@media(prefers-reduced-motion:reduce){summary::after{transition:none}}

.paare{list-style:none;margin:0 0 14px;padding:0}
.paare li{display:grid;grid-template-columns:1fr auto;gap:0 14px;padding:10px 0;border-top:1px solid var(--linie)}
.paare li:first-child{border-top:0}
.paare span,.paare small{overflow-wrap:anywhere;min-width:0}
.paare b{text-align:right;font-variant-numeric:tabular-nums}
.paare small{grid-column:1/-1;font-size:15px;color:var(--leise)}
.ja{color:var(--gut)}.nein{color:var(--schlecht)}
.punkt{display:inline-block;width:12px;height:12px;border-radius:50%;margin-right:9px}

.leiste{position:relative;height:50px;margin:4px 0 6px}
.leiste::before{content:"";position:absolute;inset:11px 0 auto;height:6px;border-radius:3px;background:var(--linie)}
.leiste .gut{position:absolute;top:11px;right:0;height:6px;border-radius:0 3px 3px 0;background:var(--sport)}
.leiste b{position:absolute;top:5px;width:2px;height:18px;margin-left:-1px;background:var(--text)}
.leiste b span{position:absolute;top:21px;left:0;white-space:nowrap;font-size:14px;font-weight:400;color:var(--leise)}
.leiste b .links{left:auto;right:0}
.leiste .jetzt{top:3px;width:22px;height:22px;margin-left:-11px;border-radius:50%;background:var(--sport);
border:3px solid var(--flaeche);box-shadow:0 0 0 2px var(--text)}

section{background:var(--flaeche);border-radius:18px;padding:20px 20px 8px;margin:22px 0}
section h2{font:700 28px/1.1 var(--gross);margin:0 0 10px}
.stand{font:700 50px/1 var(--gross);margin:0 0 6px}
.kurve{margin:0 0 10px;touch-action:pan-y}
.kurve svg{display:block;width:100%;height:auto;overflow:visible}
.kurve polyline{fill:none;stroke:var(--text);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.kurve circle{fill:var(--text);stroke:var(--flaeche);stroke-width:2}
.kurve .null{stroke:var(--leise);stroke-width:1;stroke-dasharray:3 4;opacity:.6}
.kurve .lupe{font-size:15px;color:var(--leise);margin:0 0 2px}
.fehler{border:2px solid var(--schlecht)}
.klein{font-size:15px;color:var(--leise)}
.klein a{color:var(--text)}
</style></head><body><main>
<p class="kopf"><b>Value Radar</b><span>@@STAND@@</span></p>
<h1>@@TITEL@@</h1>
@@EINLEITUNG@@
@@FEHLER@@
@@KARTEN@@
@@PRUEFEN@@
<section><h2>Wettbuch mit Spielgeld</h2>@@BILANZ@@</section>
<section><h2>Heute abgesucht</h2>@@ABGESUCHT@@</section>
<p class="klein">Value heißt: Die Quote ist höher als die faire Quote der Vergleichsmärkte. Einzelne Wetten gehen
trotzdem oft verloren, und ein Gewinn ist nicht sicher. Setze nur Geld, dessen Verlust dir nicht wehtut.
Hilfe bei Spielsucht: <a href="tel:08001372700">0800 1 37 27 00</a> (kostenlos).</p>
</main><script>
const eur=x=>x.toLocaleString("de-DE",{style:"currency",currency:"EUR"}),feld=document.getElementById("kasse");
function rechne(){const k=parseFloat(feld.value.replace(",","."))||0;let s=0;
document.querySelectorAll("[data-anteil]").forEach(e=>{const b=Math.round(e.dataset.anteil*k*100)/100;s+=b;e.textContent=eur(b)});
document.getElementById("summe").textContent=eur(s)}
if(feld){try{feld.value=localStorage.getItem("kasse")||feld.value}catch(e){}
feld.addEventListener("input",()=>{rechne();try{localStorage.setItem("kasse",feld.value)}catch(e){}});rechne()}
const tag=d=>d.toLocaleDateString("de-DE",{timeZone:"Europe/Berlin"}),jetzt=new Date();
document.querySelectorAll("[data-beginn]").forEach(e=>{const d=new Date(e.dataset.beginn),z=e.querySelector("time"),
n=tag(d)===tag(jetzt)?"Heute":tag(d)===tag(new Date(+jetzt+864e5))?"Morgen":"";
if(n)z.textContent=n+", "+z.textContent.slice(-5);
if(d<=jetzt){e.classList.add("vorbei");e.querySelector(".los").hidden=false}});
document.querySelectorAll(".kurve").forEach(k=>{const p=JSON.parse(k.dataset.punkte),l=k.querySelector(".lupe"),
c=k.querySelector("circle"),s=k.querySelector("svg"),t=l.textContent,e=p[p.length-1];
const zeig=q=>{c.setAttribute("cx",q[0]);c.setAttribute("cy",q[1])};
s.addEventListener("pointermove",v=>{const r=s.getBoundingClientRect(),x=(v.clientX-r.left)/r.width*320;
const q=p.reduce((a,b)=>Math.abs(b[0]-x)<Math.abs(a[0]-x)?b:a);zeig(q);l.textContent=q[2]+": "+q[3]});
s.addEventListener("pointerleave",()=>{zeig(e);l.textContent=t})});
</script></body></html>
"""


def baue_seite(tipps, verdaechtig, verglichen, wetten, ligen, bericht, fehler, dienst, jetzt):
    n = len(tipps)
    if n:
        titel = f"{n} Value&nbsp;Bet{'s' if n > 1 else ''} gefunden"
        einleitung = (
            '<p class="budget">Bei <label><input id="kasse" inputmode="decimal" value="100" '
            'aria-label="Meine Wettkasse in Euro"> € Wettkasse</label> sind das zusammen höchstens '
            f'<b id="summe">{prozent(sum(t["anteil"] for t in tipps), 2)}</b>.</p>')
    else:
        titel = "Heute kein vollständiges Ergebnis" if fehler else "Heute keine Wette"
        grund = (f"{verglichen} Spiele verglichen, kein Anbieter zahlt klar mehr als die faire Quote."
                 if verglichen else "Gerade gibt es kein Spiel, das sich vergleichen lässt.")
        einleitung = f"<p>{grund} Morgen früh wird neu gesucht.</p>"
    pruefen = ""
    if verdaechtig:
        zeilen = "".join(
            f"<li><span>{punkt(t['sport'])}{html.escape(tippname(t))}</span><b>{zahl(t['quote'])}</b>"
            f"<small>{html.escape(t['heim'])} – {html.escape(t['gast'])} bei {html.escape(t['anbieter'])}, "
            f"fair wären {zahl(1 / t['chance'])}</small></li>" for t in verdaechtig)
        pruefen = ("<section><h2>Nicht spielen, erst prüfen</h2><p>Diese Quoten wirken zu gut. "
                   f'Meist sind sie veraltet oder ein Fehler.</p><ul class="paare">{zeilen}</ul></section>')
    abgesucht = "".join(f"<li><span>{punkt(sport)}{html.escape(liga)}</span>"
                        f"<b>{anzahl} {'Spiel' if anzahl == 1 else 'Spiele'}</b></li>"
                        for liga, sport, anzahl in ligen)
    abgesucht = (f'<ul class="paare">{abgesucht}</ul>' if ligen else
                 f"<p>In den nächsten {FENSTER_STUNDEN} Stunden beginnt kein Spiel in deinen Ligen.</p>")
    abgesucht += ('<details><summary>Technische Angaben</summary><p class="klein">'
                  + html.escape(" ".join(bericht))
                  + (f" Übrige Gratis-Abfragen: {html.escape(str(dienst.uebrig))}."
                     if dienst.uebrig is not None else "") + "</p></details>")
    ersatz = {
        "SCHRIFT": SCHRIFT, "TITEL": titel, "EINLEITUNG": einleitung,
        "STAND": f"Stand {wann(jetzt.isoformat())} Uhr",
        "FEHLER": '<section class="fehler"><h2>Diese Abfragen sind gescheitert</h2><p>'
                  + "<br>".join(map(html.escape, fehler)) + "</p></section>" if fehler else "",
        "KARTEN": "\n".join(map(karte, tipps)), "PRUEFEN": pruefen,
        "BILANZ": bilanz(wetten), "ABGESUCHT": abgesucht,
    }
    seite = VORLAGE
    for name, wert in ersatz.items():
        seite = seite.replace(f"@@{name}@@", wert)
    SEITE.parent.mkdir(exist_ok=True)
    SEITE.write_text(seite, encoding="utf-8")


# ---------------------------------------------------------------- Ablauf

def main():
    schluessel = os.environ.get("ODDS_API_KEY")
    if not schluessel:
        sys.exit("ODDS_API_KEY fehlt. Im GitHub-Projekt unter Settings, Secrets and variables, Actions anlegen.")
    jetzt = datetime.now(timezone.utc)
    dienst, fehler, bericht = Dienst(schluessel), [], []
    wetten = json.loads(WETTBUCH.read_text(encoding="utf-8")) if WETTBUCH.exists() else []

    tipps, verdaechtig, spiele_je_liga, ausgelassen = [], [], [], []
    gesamt = verglichen = 0
    geliefert = dict.fromkeys([*ANBIETER, *VERGLEICH], 0)
    for liga_key, liga, sport in aktive_ligen(dienst):
        if dienst.verbraucht >= BUDGET_QUOTEN:
            ausgelassen.append(liga)
            continue
        try:
            spiele = dienst.hole(
                f"/{liga_key}/odds/", bookmakers=",".join([*ANBIETER, *VERGLEICH]),
                markets="h2h", oddsFormat="decimal",
                commenceTimeFrom=f"{jetzt:%Y-%m-%dT%H:%M:%SZ}",
                commenceTimeTo=f"{jetzt + timedelta(hours=FENSTER_STUNDEN):%Y-%m-%dT%H:%M:%SZ}")
        except RuntimeError as e:
            fehler.append(f"Quoten {liga}: {e}")
            continue
        if spiele:
            spiele_je_liga.append((liga, sport, len(spiele)))
        offene = {w["id"]: w for w in wetten if w["status"] == "offen"}
        for spiel in spiele:
            if zeit(spiel["commence_time"]) <= jetzt:
                continue
            gesamt += 1
            verglichen += vergleichbar(spiel)
            for key in siegquoten(spiel):
                if key in geliefert:
                    geliefert[key] += 1
            if spiel["id"] in offene:
                w = offene[spiel["id"]]
                w["beginn"] = spiel["commence_time"]
                w["spaetere_chance"] = spaetere_chance(spiel, w["ausgang"]) or w["spaetere_chance"]
            if t := bewerte(spiel, liga, sport):
                (tipps if t["value"] <= MAX_VALUE else verdaechtig).append(t)

    rechne_offene_ab(dienst, wetten, jetzt, fehler)
    tipps.sort(key=lambda t: t["beginn"])
    neu = trage_ein(wetten, tipps, jetzt)

    bericht.append(f"Spiele der nächsten {FENSTER_STUNDEN} Stunden: "
                   + (", ".join(f"{name} ({n})" for name, _, n in spiele_je_liga) or "keine") + ".")
    namen = {k: n for k, (n, _) in ANBIETER.items()} | VERGLEICH
    bericht.append(f"Vergleichen ließen sich {verglichen} von {gesamt}. Gelieferte Quoten: "
                   + ", ".join(f"{namen[k]} {n}" for k, n in geliefert.items()) + ".")
    # Fehlende Daten sollen nie wie "heute keine Value Bet" aussehen.
    if gesamt >= 10 and verglichen == 0:
        fehler.append(f"Keines von {gesamt} Spielen ließ sich vergleichen, es fehlen Quoten.")
    if ausgelassen:
        bericht.append("Tagesbudget erreicht, nicht abgesucht: " + ", ".join(ausgelassen) + ".")

    WETTBUCH.write_text(json.dumps(wetten, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    STATUS.write_text(json.dumps({
        "name": "Value Radar", "status": "Fehler" if fehler else "aktiv",
        "last_run": jetzt.isoformat(), "detail": f"{neu} neue Value Bets gefunden",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    baue_seite(tipps, verdaechtig, verglichen, wetten, spiele_je_liga, bericht, fehler, dienst, jetzt)

    print("\n".join(bericht))
    print(f"{len(tipps)} Value Bets, {neu} neu im Wettbuch, {len(verdaechtig)} verdächtig. "
          f"Credits: {dienst.verbraucht} verbraucht, {dienst.uebrig} übrig.")
    for f in fehler:
        print(f"::error::{f}")
    return 1 if fehler else 0


# Schrift der grossen Zahlen und Namen, eingebettet, damit die Seite nichts
# von fremden Servern laedt. Saira Condensed, Copyright 2016 The Saira Project
# Authors (omnibus.type@gmail.com), SIL Open Font License 1.1.
SCHRIFT = """@font-face{font-family:"Saira Condensed";font-weight:700;unicode-range:U+0-FF,U+131,U+152-153,U+2000-206F,U+20AC,U+2212;
src:url(data:font/woff2;base64,\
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) format("woff2")}
@font-face{font-family:"Saira Condensed";font-weight:700;unicode-range:U+100-130,U+132-151,U+154-24F,U+1E00-1EFF;
src:url(data:font/woff2;base64,\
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) format("woff2")}"""


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as e:
        sys.exit(f"::error::{e}")
