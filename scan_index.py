import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import pandas as pd
import yfinance as yf

# ---- Einstellungen (hier kannst du später Werte ändern) ----
LISTE = "aktien.csv"   # wird von liste_erstellen.py angelegt
AUSGABE = os.path.join("docs", "ergebnis.json")   # diese Datei liest die Web-App
KURS_ORDNER = os.path.join("docs", "kurse")       # je Aktie eine kleine Datei mit Kerzen (für Charts ohne Signal)
ZEITRAUM = "1y"        # so viel Kursverlauf wird geladen
N = 5                  # Fenster: so viele Tage links und rechts werden verglichen
MAX_ALTER_TAGE = 5     # Signale, die älter sind (in Handelstagen), werden nicht angezeigt
MAX_ABSTAND_PROZENT = 5  # aktive Setups werden nur gezeigt, wenn der Kurs höchstens so weit vom Ausbruch entfernt ist
MAX_RUECKSETZER_PROZENT = 3  # Rücksetzer im Trend: Kurs höchstens so weit über (Long) bzw. unter (Short) dem letzten Punkt 3
BLOCK = 100            # so viele Aktien werden pro Abruf geladen
KURS_TAGE = 160        # so viele Handelstage (Open/High/Low/Close) bekommt jeder Treffer für den Chart in der App
VOLUMEN_TAGE = 20      # so viele Handelstage zählen für das durchschnittliche Handelsvolumen
WAEHRUNG = {"S&P 500": "USD", "DAX 40": "EUR"}   # Währung der Kurse je Index (Yahoo liefert die Heimatwährung)
MAX_NACHLADEN = 150    # so viele Aktien mit fehlendem letzten Handelstag werden einzeln nachgeladen
# -------------------------------------------------------------


def finde_wendepunkte(close, n):
    """Findet Hochs und Tiefs anhand der Schlusskurse.
    Ein Hoch: der Schlusskurs ist der höchste im Fenster von n Tagen davor bis n Tagen danach.
    Ein Tief: der Schlusskurs ist der niedrigste in diesem Fenster."""
    werte = close.values
    hochs, tiefs = [], []
    for i in range(n, len(werte) - n):
        fenster = werte[i - n : i + n + 1]
        if fenster.max() == fenster.min():      # komplett flaches Fenster: kein Wendepunkt
            continue
        if werte[i] == fenster.max():
            hochs.append(i)
        if werte[i] == fenster.min():
            tiefs.append(i)
    return hochs, tiefs


def abwechselnd(close, hochs, tiefs):
    """Sorgt dafür, dass sich Hochs und Tiefs immer abwechseln.
    Folgen zwei Hochs direkt aufeinander (ohne Tief dazwischen), bleibt nur das höhere.
    Folgen zwei Tiefs direkt aufeinander, bleibt nur das tiefere."""
    punkte = sorted([(i, "Hoch") for i in hochs] + [(i, "Tief") for i in tiefs])
    ergebnis = []
    for i, art in punkte:
        if ergebnis and ergebnis[-1][1] == art:
            j = ergebnis[-1][0]
            if art == "Hoch":
                besser = close.iloc[i] > close.iloc[j]
            else:
                besser = close.iloc[i] < close.iloc[j]
            if besser:
                ergebnis[-1] = (i, art)
        else:
            ergebnis.append((i, art))
    return ergebnis


def finde_ausbruch(werte, ab_index, ebene2, ebene3, bis_index):
    """Sucht den ersten Schlusskurs nach Punkt 3, der über Punkt 2 liegt.
    Fällt vorher ein Schlusskurs unter Punkt 3, gibt es kein Signal."""
    for j in range(ab_index + 1, bis_index + 1):
        if werte[j] < ebene3:
            return None
        if werte[j] > ebene2:
            return j
    return None


def suche_123(close, punkte, richtung):
    """Prüft die Kette 1-2-3-2-3... und sucht den Ausbruch über Punkt 2.
    richtung "auf": 1 = Tief, 2 = Hoch, 3 = höheres Tief ... Signal: Schlusskurs ÜBER Punkt 2.
    richtung "ab": alles spiegelverkehrt. Signal: Schlusskurs UNTER Punkt 2.
    Intern werden die Kurse im Abwärtsfall mit -1 multipliziert, dann gilt dieselbe Logik."""
    vz = 1 if richtung == "auf" else -1
    tief_art = "Tief" if richtung == "auf" else "Hoch"
    werte = [vz * float(x) for x in close.values]

    phase = None            # None, "nach_1", "nach_2", "nach_3"
    anker = None            # letzter gültiger Punkt 1 oder 3
    ebene2 = ebene3 = idx3 = None
    kette = []              # aktuelle Kette als (Position, Nummer)
    ketten = []             # fertige Ketten mit mindestens 1-2-3
    signale = []            # (Tag des Ausbruchs, Punkt 2, Punkt 3)

    for i, art in punkte:
        k = werte[i]
        if art == tief_art:
            if phase is None or (phase == "nach_1" and k < anker):
                anker = k
                kette = [(i, 1)]
                phase = "nach_1"
            elif phase == "nach_2":
                if k > anker:                       # höheres Tief -> Punkt 3
                    ebene3, idx3, anker = k, i, k
                    kette.append((i, 3))
                    phase = "nach_3"
                else:                               # tieferes Tief -> Kette gebrochen
                    if any(n == 3 for _, n in kette):
                        ketten.append(kette)
                    anker, kette, phase = k, [(i, 1)], "nach_1"
            elif phase == "nach_3" and k < ebene3:  # tiefer als Punkt 3 -> gebrochen
                ketten.append(kette)
                anker, kette, phase = k, [(i, 1)], "nach_1"
        else:
            if phase == "nach_1":                   # erstes Hoch nach 1 -> Punkt 2
                ebene2 = k
                kette.append((i, 2))
                phase = "nach_2"
            elif phase == "nach_2" and k > ebene2:  # höheres Hoch vor Punkt 3 -> 2 wandert
                ebene2 = k
                kette[-1] = (i, 2)
            elif phase == "nach_3" and k > ebene2:  # neues höheres Hoch -> neuer Punkt 2
                j = finde_ausbruch(werte, idx3, ebene2, ebene3, i)
                if j is not None:
                    signale.append((j, vz * ebene2, vz * ebene3))
                ebene2 = k
                kette.append((i, 2))
                phase = "nach_2"
            # ein niedrigeres Hoch zwischen 3 und dem nächsten 2 wird ignoriert

    # Rücksetzer: bestätigter Trend (die Kette hatte schon einen Punkt 3 und danach einen Ausbruch zu einem neuen 2),
    # jetzt läuft die Korrektur zum nächsten Punkt 3. Der letzte Punkt 3 (anker) ist die Linie, die halten muss.
    ruecksetzer = None
    if phase == "nach_2" and any(n == 3 for _, n in kette):
        idx2 = kette[-1][0]
        if all(werte[j] >= anker for j in range(idx2 + 1, len(werte))):     # seit dem letzten 2 kein Schluss unter 3
            ruecksetzer = (vz * ebene2, vz * anker)

    zustand = None
    if phase == "nach_3":                           # offenes Setup am Ende der Daten
        j = finde_ausbruch(werte, idx3, ebene2, ebene3, len(werte) - 1)
        if j is not None:
            signale.append((j, vz * ebene2, vz * ebene3))
        else:
            zustand = (vz * ebene2, vz * ebene3)    # wartet auf Ausbruch
    if any(n == 3 for _, n in kette):
        ketten.append(kette)
    return ketten, signale, zustand, ruecksetzer


def waehle_kette(ketten, close, e3):
    """Wählt die Kette, deren Punkt 3 genau den Kurs e3 hat (sonst die letzte Kette)."""
    for kette in reversed(ketten):
        for i, nr in kette:
            if nr == 3 and abs(float(close.iloc[i]) - e3) < 1e-6:
                return kette
    return ketten[-1] if ketten else []


def pruefe_aktie(close):
    """Prüft eine Aktie in beide Richtungen. Gibt eine Liste von Treffern zurück
    (frische Signale und aktive Setups mit Kette für den Chart)."""
    hochs, tiefs = finde_wendepunkte(close, N)
    punkte = abwechselnd(close, hochs, tiefs)
    letzter = len(close) - 1
    kurs = float(close.iloc[-1])
    treffer = []
    for richtung in ("auf", "ab"):
        ketten, signale, zustand, ruecksetzer = suche_123(close, punkte, richtung)
        for j, e2, e3 in signale:
            alter = letzter - j
            if alter <= MAX_ALTER_TAGE:
                treffer.append({"art": "signal", "richtung": "long" if richtung == "auf" else "short",
                                "signal_index": j, "tage_her": alter, "punkt2": e2, "punkt3": e3,
                                "kurs": kurs, "kette": waehle_kette(ketten, close, e3)})
        if zustand:
            abstand = abs(zustand[0] / kurs - 1) * 100
            if abstand <= MAX_ABSTAND_PROZENT:
                treffer.append({"art": "setup", "richtung": "long" if richtung == "auf" else "short",
                                "signal_index": None, "abstand": abstand, "punkt2": zustand[0],
                                "punkt3": zustand[1], "kurs": kurs,
                                "kette": waehle_kette(ketten, close, zustand[1])})
        if ruecksetzer:
            e2, e3 = ruecksetzer
            ueber3 = (kurs / e3 - 1) * 100 * (1 if richtung == "auf" else -1)     # wie weit der Kurs noch von 3 weg ist
            risiko, chance = abs(kurs - e3), abs(e2 - kurs)
            noch_unter_2 = kurs < e2 if richtung == "auf" else kurs > e2
            if 0 < ueber3 <= MAX_RUECKSETZER_PROZENT and noch_unter_2:
                treffer.append({"art": "ruecksetzer", "richtung": "long" if richtung == "auf" else "short",
                                "signal_index": None, "abstand": ueber3, "punkt2": e2, "punkt3": e3, "kurs": kurs,
                                "crv": chance / risiko if risiko > 0 else None,
                                "kette": waehle_kette(ketten, close, e3)})
    return treffer


def hole_eurusd():
    """Holt den letzten Wechselkurs: wie viele US-Dollar ein Euro kostet. Bei Fehlern (None, None)."""
    for versuch in range(3):
        try:
            kurse = yf.Ticker("EURUSD=X").history(period="10d")["Close"].dropna()
            kurs = float(kurse.iloc[-1])
            if 0.5 < kurs < 2:
                return round(kurs, 5), kurse.index[-1].strftime("%Y-%m-%d")
        except Exception as fehler:
            print(f"  Wechselkurs: Versuch {versuch + 1} fehlgeschlagen ({fehler})")
        time.sleep(1)
    return None, None


def volumen_kennzahlen(serien, indizes):
    """Durchschnittliches Handelsvolumen der letzten VOLUMEN_TAGE Tage je Aktie.
    Die Einstufung hoch/mittel/niedrig ist ein Drittel-Vergleich innerhalb desselben Index (nach Umsatz = Stück x Kurs).
    Hinweis: Yahoo liefert bei deutschen Aktien nur das Xetra-Volumen, nicht den Handel an allen Börsen."""
    kennzahlen, je_index = {}, {}
    for ticker, df in serien.items():
        letzte = df.iloc[-VOLUMEN_TAGE:]
        stueck = float(letzte["Volume"].mean())
        umsatz = float((letzte["Volume"] * letzte["Close"]).mean())
        kennzahlen[ticker] = {"volumen": round(stueck / 1000, 1), "umsatz": round(umsatz / 1e6, 2), "volumen_klasse": None}
        if umsatz > 0:
            je_index.setdefault(indizes.get(ticker, "-"), []).append((umsatz, ticker))
    for gruppe in je_index.values():
        gruppe.sort(reverse=True)
        m = len(gruppe)
        for rang, (_, ticker) in enumerate(gruppe):
            kennzahlen[ticker]["volumen_klasse"] = "hoch" if rang < m / 3 else ("niedrig" if rang >= 2 * m / 3 else "mittel")
    return kennzahlen


def kerzen_daten(df):
    """Die letzten KURS_TAGE Kerzen im Format der App: Datum, Eröffnung, Hoch, Tief, Schluss, Volumen (Tausend Stück)."""
    fenster = df.iloc[-KURS_TAGE:]
    stellen = 3 if float(df["Close"].iloc[-1]) < 5 else 2      # sehr billige Aktien brauchen eine Stelle mehr

    def runde(spalte):
        return [round(float(x), stellen) for x in fenster[spalte].values]

    return {"d": [d.strftime("%Y-%m-%d") for d in fenster.index], "o": runde("Open"), "h": runde("High"),
            "l": runde("Low"), "c": runde("Close"), "v": [int(round(float(x) / 1000)) for x in fenster["Volume"].values]}


def kursdatei_name(ticker):
    return os.path.join(KURS_ORDNER, ticker.replace("/", "_") + ".json")


def lies_kursdatei(ticker):
    """Liest die Kerzen eines früheren Laufs aus docs/kurse/<Kürzel>.json (oder None)."""
    try:
        with open(kursdatei_name(ticker), encoding="utf-8") as f:
            k = json.load(f)
        df = pd.DataFrame({"Open": k["o"], "High": k["h"], "Low": k["l"], "Close": k["c"],
                           "Volume": [float(x) * 1000 for x in k["v"]]},
                          index=pd.to_datetime(k["d"]))
        return df.astype(float)
    except Exception:
        return None


def ergaenze_aus_kursdateien(serien, bis):
    """Hängt Tage an, die ein früherer Lauf schon hatte, die Yahoo jetzt aber (noch) nicht liefert.
    Grund: Läuft der Screener früh morgens, fehlt bei Yahoo für europäische Aktien oft der Vortag;
    der Abendlauf nach Xetra-Schluss hat ihn aber schon gespeichert. Nur Tage bis einschließlich 'bis'."""
    ergaenzt = 0
    for t, s in list(serien.items()):
        alt = lies_kursdatei(t)
        if alt is None or not len(s):
            continue
        grenze = bis.get(t) if isinstance(bis, dict) else bis
        if grenze is None:
            continue
        neu = alt[(alt.index > s.index[-1]) & (alt.index <= grenze)]
        if len(neu):
            serien[t] = pd.concat([s, neu[s.columns]])
            ergaenzt += 1
    if ergaenzt:
        print(f"  Aus dem vorherigen Lauf ergänzt: {ergaenzt} Aktien")
    return ergaenzt


def schreibe_kursdateien(serien, aufraeumen=True):
    """Schreibt docs/kurse/<Kürzel>.json für jede Aktie und löscht (mit aufraeumen) Dateien von Aktien,
    die nicht mehr dabei sind."""
    if not serien:
        return
    os.makedirs(KURS_ORDNER, exist_ok=True)
    namen = set()
    for ticker, df in serien.items():
        namen.add(os.path.basename(kursdatei_name(ticker)))
        with open(kursdatei_name(ticker), "w", encoding="utf-8") as f:
            json.dump(kerzen_daten(df), f, separators=(",", ":"))
    for datei in (os.listdir(KURS_ORDNER) if aufraeumen else []):
        if datei.endswith(".json") and datei not in namen:
            os.remove(os.path.join(KURS_ORDNER, datei))
    print(f"Kursdateien für {len(namen)} Aktien in {KURS_ORDNER} geschrieben")


def baue_eintrag(ticker, name, index_name, df, t):
    """Wandelt einen Treffer in einen Eintrag für die JSON-Datei um (inklusive Kerzendaten für den Chart)."""
    close = df["Close"]
    fenster = df.iloc[-KURS_TAGE:]
    start_pos = len(df) - len(fenster)
    stellen = 3 if t["kurs"] < 5 else 2

    eintrag = {
        "kuerzel": ticker, "name": name, "index": index_name, "waehrung": WAEHRUNG.get(index_name, "EUR"),
        "richtung": t["richtung"],
        "stand": close.index[-1].strftime("%Y-%m-%d"),
        "punkt2": round(t["punkt2"], 2), "punkt3": round(t["punkt3"], 2), "kurs": round(t["kurs"], 2),
        "kurse": kerzen_daten(df),
        "kette": [{"d": close.index[i].strftime("%Y-%m-%d"), "nr": nr, "c": round(float(close.iloc[i]), stellen)}
                  for i, nr in t["kette"] if i >= start_pos],
    }
    if t["art"] == "signal":
        eintrag["signaltag"] = close.index[t["signal_index"]].strftime("%Y-%m-%d")
        eintrag["tage_her"] = t["tage_her"]
    else:
        eintrag["abstand"] = round(t["abstand"], 1)
    if t.get("crv") is not None:
        eintrag["crv"] = round(t["crv"], 2)
    return eintrag


FELDER = ("Open", "High", "Low", "Close", "Volume")


ROHFELDER = FELDER + ("Adj Close",)


def lade_block(tickers):
    """Lädt Open/High/Low/Close/Volumen für einen Block von Aktien. Gibt je Feld eine Tabelle zurück (eine Spalte je Aktie).
    Die Kurse kommen unbereinigt; die Bereinigung um Dividenden/Splits macht baue_serie selbst. Grund: Yahoo liefert bei
    europäischen Aktien für den letzten Tag oft noch keinen bereinigten Kurs ("Adj Close"). Mit auto_adjust=True wird
    der Schlusskurs dieses Tages dann leer und der Tag fällt weg."""
    daten = yf.download(tickers, period=ZEITRAUM, auto_adjust=False, progress=False, threads=True)
    tabellen = {}
    for feld in ROHFELDER:
        if feld in daten:
            tabelle = daten[feld]
        elif feld == "Adj Close":
            tabelle = daten["Close"]                  # ohne bereinigte Kurse: unbereinigt verwenden
        else:
            tabelle = daten["Close"] * 0              # fehlt das Volumen, wird 0 eingesetzt
        if isinstance(tabelle, pd.Series):
            tabelle = tabelle.to_frame(tickers[0])
        tabellen[feld] = tabelle
    return tabellen


def bereinige(df):
    """Bereinigt eine Kerzen-Tabelle (Spalten Open/High/Low/Close/Adj Close/Volume) um Dividenden und Splits wie
    auto_adjust: alle Kurse mal (Adj Close / Close). Fehlt der Faktor an einem Tag (typisch: der letzte Tag),
    gilt der vom Vortag. Datum ohne Uhrzeit und Zeitzone."""
    df = df[df["Close"].notna()].copy()
    if "Adj Close" in df:
        faktor = (df["Adj Close"] / df["Close"]).where(lambda f: (f > 0) & (f < 10))
        faktor = faktor.ffill().bfill().fillna(1.0)
        for feld in ("Open", "High", "Low", "Close"):
            df[feld] = df[feld] * faktor
        df = df.drop(columns=["Adj Close"])
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    df.index = idx.normalize()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df


def baue_serie(tabellen, ticker):
    """Macht aus den Tabellen eine Kerzen-Tabelle für eine Aktie. Tage ohne Schlusskurs fallen weg.
    Fehlt bei einem Tag Open/High/Low, wird der Schlusskurs eingesetzt."""
    df = bereinige(pd.DataFrame({feld: tabellen[feld][ticker] for feld in ROHFELDER}))
    for feld in ("Open", "High", "Low"):
        df[feld] = df[feld].fillna(df["Close"])
    df["Volume"] = df["Volume"].fillna(0)
    df["High"] = df[["High", "Open", "Close"]].max(axis=1)   # Sicherheitsnetz gegen unstimmige Daten
    df["Low"] = df[["Low", "Open", "Close"]].min(axis=1)
    return df


def zeige_tabelle(eintraege, art):
    """Gibt die Treffer als Tabelle im Terminal aus."""
    if not eintraege:
        print("Keine Treffer.")
        return
    zeilen = []
    for e in eintraege:
        z = {"Aktie": e["kuerzel"], "Name": e["name"][:24], "Index": e["index"],
             "Richtung": "Long (aufwärts)" if e["richtung"] == "long" else "Short (abwärts)"}
        if art == "signal":
            z.update({"Signaltag": datetime.strptime(e["signaltag"], "%Y-%m-%d").strftime("%d.%m.%Y"),
                      "Tage her": e["tage_her"], "Punkt 2": e["punkt2"], "Punkt 3": e["punkt3"],
                      "Schlusskurs": e["kurs"]})
        elif art == "ruecksetzer":
            z.update({"Punkt 3 (Stop)": e["punkt3"], "Schlusskurs": e["kurs"], "Abstand zu 3 %": e["abstand"],
                      "Punkt 2": e["punkt2"], "CRV": e.get("crv")})
        else:
            z.update({"Ausbruch bei": e["punkt2"], "Schlusskurs": e["kurs"], "Abstand %": e["abstand"]})
        zeilen.append(z)
    print(pd.DataFrame(zeilen).to_string(index=False))


def lade_serien(tickers):
    """Lädt alle Kurse blockweise. Gibt die Kursreihen je Aktie und die Aktien ohne Daten zurück."""
    serien, ohne_daten = {}, []
    gesamt = (len(tickers) + BLOCK - 1) // BLOCK
    for b in range(0, len(tickers), BLOCK):
        block = tickers[b : b + BLOCK]
        nr = b // BLOCK + 1
        try:
            tabellen = lade_block(block)
        except Exception as fehler:
            ohne_daten += block
            print(f"  Block {nr}/{gesamt}: Abruf fehlgeschlagen ({fehler})")
            continue
        for ticker in block:
            if ticker not in tabellen["Close"].columns:
                ohne_daten.append(ticker)
                continue
            df = baue_serie(tabellen, ticker)
            if len(df) < 40:
                ohne_daten.append(ticker)
                continue
            serien[ticker] = df
        print(f"  Block {nr}/{gesamt} fertig")
    return serien, ohne_daten


def referenzdatum(serien):
    """Der neueste Handelstag, den die Datenquelle für mindestens 10 Aktien liefert."""
    zaehler = Counter(s.index[-1] for s in serien.values())
    kandidaten = [d for d, n in zaehler.items() if n >= min(10, len(serien))]
    return max(kandidaten) if kandidaten else None


def tageskerzen_aus_stunden(ticker):
    """Fasst die Stundenkerzen der letzten Tage je Börsentag (Ortszeit der Börse) zu Tageskerzen zusammen."""
    st = yf.Ticker(ticker).history(period="5d", interval="60m", auto_adjust=False)
    st = st[st["Close"].notna()]
    if not len(st):
        return pd.DataFrame(columns=list(FELDER), index=pd.DatetimeIndex([]), dtype=float)
    idx = pd.DatetimeIndex(st.index)
    tag = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
    g = st.groupby(tag)
    tage = pd.DataFrame({"Open": g["Open"].first(), "High": g["High"].max(), "Low": g["Low"].min(),
                         "Close": g["Close"].last(), "Volume": g["Volume"].sum()})
    for feld in ("Open", "High", "Low"):
        tage[feld] = tage[feld].fillna(tage["Close"])
    tage["High"] = tage[["High", "Open", "Close"]].max(axis=1)
    tage["Low"] = tage[["Low", "Open", "Close"]].min(axis=1)
    return tage.astype(float)


# Wann der Handelstag einer Börse fertig ist (Ortszeit der Börse, mit etwas Puffer nach Handelsschluss)
BOERSE = {"USD": ("America/New_York", (16, 15)), "EUR": ("Europe/Berlin", (17, 45))}


def erster_unfertiger_tag(waehrung):
    """Ab diesem Datum ist eine Tageskerze noch nicht fertig: heute, solange der Handel läuft oder noch kommt."""
    zone, schluss = BOERSE.get(waehrung, BOERSE["EUR"])
    jetzt = pd.Timestamp.now(tz=zone)
    heute = jetzt.tz_localize(None).normalize()
    return heute if (jetzt.hour, jetzt.minute) < schluss else heute + pd.Timedelta(days=1)


def entferne_unfertige_tage(serien, waehrung_von):
    """Entfernt die heutige Kerze, solange die Börse noch nicht geschlossen hat. So darf der Screener zu jeder
    Uhrzeit laufen (GitHub startet geplante Läufe oft Stunden später, manchmal mitten im Handel)."""
    grenzen = {w: erster_unfertiger_tag(w) for w in BOERSE}
    entfernt = 0
    for t, s in list(serien.items()):
        grenze = grenzen.get(waehrung_von(t), grenzen["EUR"])
        if len(s) and s.index[-1] >= grenze:
            rest = s[s.index < grenze]
            if len(rest):
                serien[t] = rest
            else:
                del serien[t]
            entfernt += 1
    if entfernt:
        print(f"Unfertige Tageskerze von heute bei {entfernt} Aktien entfernt (Börse noch offen)")


def europa_aus_stunden(serien, tickers):
    """Ergänzt bei europäischen Aktien fertige Börsentage aus Stundenkerzen, die in den Tageskerzen (noch) fehlen.
    Nach Mitternacht fehlt bei Yahoo dort oft der Vortag. Das wird hier unabhängig von den US-Aktien geprüft,
    damit es auch an US-Feiertagen auffällt. Der heutige Tag zählt erst nach Xetra-Schluss (17:45 Uhr)."""
    grenze = erster_unfertiger_tag("EUR") - pd.Timedelta(days=1)
    ergaenzt, fehler = 0, 0
    for t in tickers:
        if t not in serien:
            continue
        try:
            tage = tageskerzen_aus_stunden(t)
            neu = tage[(tage.index > serien[t].index[-1]) & (tage.index <= grenze)]
            if len(neu):
                serien[t] = pd.concat([serien[t], neu[serien[t].columns]])
                ergaenzt += 1
        except Exception:
            fehler += 1
        time.sleep(0.2)
    print(f"Europäische Aktien: {ergaenzt} um fehlende Tage aus Stundenkerzen ergänzt"
          + (f", {fehler} Abrufe fehlgeschlagen" if fehler else ""))


def hole_nach(serien, ref_von):
    """Lädt Aktien, denen der neueste Handelstag ihres Index fehlt, einzeln nach. ref_von: Kürzel -> Handelstag.
    Gibt die Aktien zurück, die danach immer noch einen älteren Datenstand haben."""
    veraltet = [t for t, s in serien.items() if ref_von.get(t) is not None and s.index[-1] < ref_von[t]]
    if not veraltet:
        return []
    print(f"\n{len(veraltet)} Aktien haben nicht den neuesten Handelstag ihres Index.")
    if len(veraltet) > MAX_NACHLADEN:
        print("  Zu viele für einen Einzelabruf (vermutlich Feiertag an einer Börse). Sie werden markiert.")
        return veraltet
    for i, t in enumerate(veraltet):
        ref = ref_von[t]
        zeigen = i < 3                                   # für die ersten drei steht im Protokoll, was geliefert wurde
        try:
            neu = baue_serie(lade_block([t]), t)
            if zeigen:
                print(f"    {t}: Einzelabruf liefert bis {neu.index[-1]:%d.%m.%Y}")
            if len(neu) >= 40 and neu.index[-1] > serien[t].index[-1]:
                serien[t] = neu
                continue
        except Exception as fehler:
            if zeigen:
                print(f"    {t}: Einzelabruf fehlgeschlagen ({fehler})")
        time.sleep(0.5)
        # zweiter Weg: Ticker.history mit festem Zeitraum; nur die fehlenden neuen Tage werden angehängt
        try:
            roh = yf.Ticker(t).history(start=(ref - pd.Timedelta(days=30)).strftime("%Y-%m-%d"),
                                        end=(ref + pd.Timedelta(days=3)).strftime("%Y-%m-%d"), auto_adjust=False)
            roh = roh.reindex(columns=list(ROHFELDER))
            if roh["Adj Close"].isna().all():
                roh["Adj Close"] = roh["Close"]
            roh["Volume"] = roh["Volume"].fillna(0)
            kurz = bereinige(roh)
            for feld in ("Open", "High", "Low"):
                kurz[feld] = kurz[feld].fillna(kurz["Close"])
            if zeigen:
                print(f"    {t}: history liefert bis {kurz.index[-1]:%d.%m.%Y}" if len(kurz) else f"    {t}: history leer")
            neue_tage = kurz[kurz.index > serien[t].index[-1]]
            if len(neue_tage):
                serien[t] = pd.concat([serien[t], neue_tage[serien[t].columns]])
        except Exception as fehler:
            if zeigen:
                print(f"    {t}: history fehlgeschlagen ({fehler})")
        if serien[t].index[-1] < ref:
            time.sleep(0.3)
            # dritter Weg: Stundenkerzen der letzten Tage zu Tageskerzen zusammenfassen. Nach Mitternacht liefert Yahoo
            # bei europäischen Aktien die Tageskerze des Vortags oft nicht, die Stundenkerzen aber schon.
            # Die Näherung wird beim nächsten Lauf durch die echte Tageskerze ersetzt (dann ist der Tag nicht mehr der letzte).
            try:
                tage = tageskerzen_aus_stunden(t)
                neue_tage = tage[(tage.index > serien[t].index[-1]) & (tage.index <= ref)]
                if zeigen:
                    print(f"    {t}: Stundenkerzen liefern bis {tage.index[-1]:%d.%m.%Y}" if len(tage) else f"    {t}: Stundenkerzen leer")
                if len(neue_tage):
                    serien[t] = pd.concat([serien[t], neue_tage[serien[t].columns]])
            except Exception as fehler:
                if zeigen:
                    print(f"    {t}: Stundenkerzen fehlgeschlagen ({fehler})")
        time.sleep(0.3)
    rest = [t for t in veraltet if serien[t].index[-1] < ref_von[t]]
    print(f"  Nachgeladen: {len(veraltet) - len(rest)}, weiterhin mit älterem Datenstand: {len(rest)}")
    return rest


def nur_europa(liste):
    """Abendlauf nach Xetra-Schluss: lädt nur die europäischen Aktien und speichert ihre Kursdateien.
    Die Ergebnisdatei bleibt unverändert (die US-Börse ist um diese Zeit noch offen)."""
    europa = liste[liste["Index"].map(lambda i: WAEHRUNG.get(i, "EUR")) != "USD"]
    tickers = list(europa["Kürzel"])
    print(f"Abendlauf: {len(tickers)} europäische Aktien ...")
    serien, ohne_daten = lade_serien(tickers)
    entferne_unfertige_tage(serien, lambda t: "EUR")
    europa_aus_stunden(serien, tickers)
    ergaenze_aus_kursdateien(serien, erster_unfertiger_tag("EUR") - pd.Timedelta(days=1))   # nie gespeicherte Tage verlieren
    entferne_unfertige_tage(serien, lambda t: "EUR")
    schreibe_kursdateien(serien, aufraeumen=False)
    stand = Counter(s.index[-1].strftime("%d.%m.%Y") for s in serien.values())
    print("Letzter Handelstag in den Daten:", dict(stand), f"· ohne Daten: {len(ohne_daten)}")


def main():
    start = time.time()
    liste = pd.read_csv(LISTE, sep=";", encoding="utf-8-sig")
    if len(sys.argv) > 1 and sys.argv[1] == "europa":
        nur_europa(liste)
        return
    tickers = list(liste["Kürzel"])
    namen = dict(zip(liste["Kürzel"], liste["Name"]))
    indizes = dict(zip(liste["Kürzel"], liste["Index"]))
    print(f"{len(tickers)} Aktien in {LISTE}. Lade Kurse in Blöcken zu {BLOCK} ... (yfinance {getattr(yf, '__version__', '?')})")

    serien, ohne_daten = lade_serien(tickers)
    waehrung_von = lambda t: WAEHRUNG.get(indizes.get(t, "-"), "EUR")
    entferne_unfertige_tage(serien, waehrung_von)
    europa_aus_stunden(serien, [t for t in tickers if WAEHRUNG.get(indizes.get(t, "-"), "EUR") != "USD"])
    # neuester Handelstag je Index (US- und europäische Börsen haben verschiedene Feiertage)
    refs = {}
    for idx in sorted(set(indizes.get(t, "-") for t in serien)):
        refs[idx] = referenzdatum({t: s for t, s in serien.items() if indizes.get(t, "-") == idx})
    # Ein früherer Lauf kann schon einen neueren Handelstag gehabt haben als Yahoo jetzt liefert (z. B. fehlt nachts
    # oft die letzte Tageskerze). Dann gilt der frühere Stand; die fehlenden Tage kommen unten aus den Kursdateien.
    try:
        with open(AUSGABE, encoding="utf-8") as f:
            frueher = json.load(f).get("handelstage") or {}
    except Exception:
        frueher = {}
    for idx, tag in frueher.items():
        try:
            tag = pd.Timestamp(tag)
        except Exception:
            continue
        if idx in refs and refs[idx] is not None and refs[idx] < tag < erster_unfertiger_tag(WAEHRUNG.get(idx, "EUR")):
            print(f"{idx}: Yahoo liefert nur bis {refs[idx]:%d.%m.%Y}, ein früherer Lauf hatte schon den {tag:%d.%m.%Y}")
            refs[idx] = tag
    ref_von = {t: refs[indizes.get(t, "-")] for t in serien}
    gueltig = [r for r in refs.values() if r is not None]
    ref = max(gueltig) if gueltig else None
    print("Neuester Handelstag je Index:", {k: (v.strftime("%d.%m.%Y") if v is not None else None) for k, v in refs.items()})
    veraltet = hole_nach(serien, ref_von) if ref is not None else []
    if veraltet:
        ergaenze_aus_kursdateien(serien, ref_von)
        veraltet = [t for t in veraltet if serien[t].index[-1] < ref_von[t]]
        print(f"  Danach weiterhin mit älterem Datenstand: {len(veraltet)}")
    entferne_unfertige_tage(serien, waehrung_von)     # falls ein Nachladeweg doch eine Kerze von heute brachte
    # in der App markiert wird jede Aktie, deren letzter Tag älter ist als der neueste Handelstag insgesamt
    # (z. B. US-Aktien an einem US-Feiertag oder DAX-Aktien, falls Yahoo einen Tag gar nicht liefert)
    # Ausnahme: Börsen, deren Handelstag 'ref' noch gar nicht vorbei ist (z. B. US-Aktien bei einem Lauf am Abend)
    fertig = {w: erster_unfertiger_tag(w) for w in BOERSE}
    veraltet = [t for t, s in serien.items() if ref is not None and s.index[-1] < ref_von.get(t, ref)
                or (ref is not None and s.index[-1] < ref and fertig.get(waehrung_von(t), ref) > ref)]

    vol = volumen_kennzahlen(serien, indizes)

    signale, setups, ruecksetzer = [], [], []
    for ticker, df in serien.items():
        try:
            treffer = pruefe_aktie(df["Close"])
        except Exception as fehler:
            print(f"  Fehler bei {ticker}: {fehler}")
            ohne_daten.append(ticker)
            continue
        for t in treffer:
            eintrag = baue_eintrag(ticker, str(namen.get(ticker, "-")), indizes.get(ticker, "-"), df, t)
            eintrag.update(vol.get(ticker, {}))
            {"signal": signale, "setup": setups, "ruecksetzer": ruecksetzer}[t["art"]].append(eintrag)

    geprueft = len(tickers) - len(ohne_daten)
    if geprueft < len(tickers) * 0.5:
        # zu viele Ausfälle: lieber das alte Ergebnis behalten als ein halbes zu überschreiben
        print(f"\nFEHLER: Nur {geprueft} von {len(tickers)} Aktien konnten geprüft werden. "
              "Die Ergebnisdatei wird nicht überschrieben.")
        raise SystemExit(1)

    # Kurzliste aller geprüften Aktien (für Suche und Watchlist in der App)
    alle = []
    for ticker, df in serien.items():
        close = df["Close"]
        kurs = float(close.iloc[-1])
        vorher = float(close.iloc[-2]) if len(close) > 1 else kurs
        alle.append({"kuerzel": ticker, "name": str(namen.get(ticker, "-")), "index": indizes.get(ticker, "-"),
                     "waehrung": WAEHRUNG.get(indizes.get(ticker, "-"), "EUR"), "kurs": round(kurs, 2), "stand": close.index[-1].strftime("%Y-%m-%d"),
                     **vol.get(ticker, {}),
                     "veraenderung": round((kurs / vorher - 1) * 100, 2) if vorher else 0.0})
    alle.sort(key=lambda a: a["name"].lower())

    eur_usd, eur_usd_datum = hole_eurusd()
    print(f"Wechselkurs EUR/USD: {eur_usd} ({eur_usd_datum})" if eur_usd else "Wechselkurs konnte nicht geladen werden (Euro-Anzeige in der App ist dann aus).")

    signale.sort(key=lambda e: (e["tage_her"], e["kuerzel"]))
    setups.sort(key=lambda e: e["abstand"])
    ruecksetzer.sort(key=lambda e: e["abstand"])
    ergebnis = {
        "erstellt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "letzter_handelstag": ref.strftime("%Y-%m-%d") if ref is not None else None,
        "handelstage": {k: v.strftime("%Y-%m-%d") for k, v in refs.items() if v is not None},
        "anzahl_gesamt": len(tickers), "anzahl_geprueft": geprueft,
        "einstellungen": {"N": N, "max_alter_tage": MAX_ALTER_TAGE, "max_abstand_prozent": MAX_ABSTAND_PROZENT,
                          "max_ruecksetzer_prozent": MAX_RUECKSETZER_PROZENT, "volumen_tage": VOLUMEN_TAGE},
        "veraltet": veraltet,
        "ohne_daten": ohne_daten,
        "signale": signale, "setups": setups, "ruecksetzer": ruecksetzer,
        "alle": alle,
        "eur_usd": eur_usd, "eur_usd_datum": eur_usd_datum,
    }
    os.makedirs(os.path.dirname(AUSGABE), exist_ok=True)
    schreibe_kursdateien(serien)
    with open(AUSGABE, "w", encoding="utf-8") as f:
        json.dump(ergebnis, f, ensure_ascii=False, separators=(",", ":"))

    print(f"\nFertig nach {time.time() - start:.0f} Sekunden. Geprüft: {geprueft} von {len(tickers)} Aktien.")
    print(f"Ergebnis gespeichert in {AUSGABE} ({os.path.getsize(AUSGABE) // 1024} KB)")
    print(f"\n=== SIGNALE der letzten {MAX_ALTER_TAGE} Handelstage (Ausbruch über/unter Punkt 2) ===")
    zeige_tabelle(signale, "signal")
    print(f"\n=== AKTIVE SETUPS (1-2-3 steht, Ausbruch fehlt noch, höchstens {MAX_ABSTAND_PROZENT}% entfernt), nächste zuerst ===")
    zeige_tabelle(setups, "setup")
    print(f"\n=== RÜCKSETZER im Trend (Kurs höchstens {MAX_RUECKSETZER_PROZENT}% vom letzten Punkt 3 entfernt), nächste zuerst ===")
    zeige_tabelle(ruecksetzer, "ruecksetzer")
    if veraltet:
        print(f"\nHINWEIS: {len(veraltet)} Aktien haben einen älteren Datenstand als {ref:%d.%m.%Y}: "
              + ", ".join(veraltet[:20]) + (" ..." if len(veraltet) > 20 else ""))
    if ohne_daten:
        print(f"\nOhne ausreichende Daten ({len(ohne_daten)}): " + ", ".join(ohne_daten[:40]) + (" ..." if len(ohne_daten) > 40 else ""))


if __name__ == "__main__":
    main()
