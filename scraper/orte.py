"""Ortstabelle für die Karte des Pänz-Kalenders.

  python -m scraper.orte sammeln DATA.JSON   # neue Orte (place ohne lat/lon) in config/orte.yml aufnehmen
  python -m scraper.orte suche               # offene Orte per OpenStreetMap (Nominatim) nachschlagen
  python -m scraper.orte strassen            # große Straßen aus OpenStreetMap (Overpass) nach out/geo/strassen.json
  python -m scraper.orte pruefe              # config/orte.yml prüfen, out/orte.json neu schreiben

config/orte.yml: Liste von {place, veedel, lat, lon, quelle, stand} bzw. offen {place, veedel, versuche, grund}.
place ist der Ortstext genau wie im Kalender (data.json). out/orte.json = {"stand", "orte": {place: [lat, lon]}}
liest der Morgenlauf, um lat/lon zu setzen. Ein Treffer wird nur übernommen, wenn er nah an der Mitte des
angegebenen Stadtteils liegt (config/veedel.json). Von Hand gesetzte Einträge (quelle: hand) bleiben unberührt.
Geodaten: © OpenStreetMap-Mitwirkende (ODbL).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent.parent
ORTE = ROOT / "config" / "orte.yml"
VEEDEL = ROOT / "config" / "veedel.json"
OUT = ROOT / "out" / "orte.json"
STRASSEN = ROOT / "out" / "geo" / "strassen.json"

NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
UMLAND = {"Leverkusen", "Hürth", "Pulheim", "Bergisch Gladbach", "Odenthal", "Bonn", "Dormagen"}
RADIUS_KOELN = 4.0     # km um die Stadtteilmitte
RADIUS_UMLAND = 9.0
RADIUS_SONDER = {"Porz": 7.0}   # Sammelname für mehrere Stadtteile
MAX_SUCHE = 80         # Anfragen je Lauf (Nominatim: höchstens 1 pro Sekunde)
MAX_VERSUCHE = 3
MAX_NEU = 80           # neue Orte je sammeln
MAX_PLACE = 160
BBOX = (50.83, 6.77, 51.09, 7.17)   # Köln (Süd, West, Nord, Ost) für die Straßen
KOPF = """\
# Orte für die Karte (Pflege per Werkzeug: python -m scraper.orte). place = Ortstext genau wie im Kalender.
# quelle: osm (Nominatim, automatisch), hand (von Hand, wird nie überschrieben). Offene Orte haben kein lat/lon.
# Geodaten: © OpenStreetMap-Mitwirkende (ODbL).
"""


def heute() -> str:
    return datetime.now(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%d")


def lade() -> list[dict]:
    if not ORTE.exists():
        return []
    data = yaml.safe_load(ORTE.read_text(encoding="utf-8")) or {}
    return list(data.get("orte") or [])


def speichere(orte: list[dict]) -> None:
    orte = sorted(orte, key=lambda o: (o.get("lat") is not None, o["place"].lower()))
    text = yaml.safe_dump({"orte": orte}, allow_unicode=True, sort_keys=False, width=200)
    ORTE.write_text(KOPF + text, encoding="utf-8")


def veedel_mitten() -> dict[str, tuple[float, float]]:
    return {k: (v[0], v[1]) for k, v in json.loads(VEEDEL.read_text(encoding="utf-8")).items()}


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    dy = (a[0] - b[0]) * 111.2
    dx = (a[1] - b[1]) * 111.2 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(dx, dy)


def plausibel(lat: float, lon: float, veedel: str, mitten: dict) -> bool:
    mitte = mitten.get(veedel)
    if not mitte:
        return BBOX[0] - 0.2 < lat < BBOX[2] + 0.2 and BBOX[1] - 0.3 < lon < BBOX[3] + 0.3
    grenze = RADIUS_SONDER.get(veedel) or (RADIUS_UMLAND if veedel in UMLAND else RADIUS_KOELN)
    return km((lat, lon), mitte) <= grenze


def sauber(text: str) -> str:
    text = unicodedata.normalize("NFC", str(text)).strip()
    return re.sub(r"\s+", " ", text)


def place_ok(place: str) -> bool:
    if not place or len(place) > MAX_PLACE:
        return False
    if re.search(r"https?:|www\.|@|[<>{}`$\\]|siehe Link", place):
        return False
    return bool(re.search(r"[A-Za-zÄÖÜäöüß]", place))


def sammeln(pfad: str, alle: bool = False) -> int:
    """Neue Orte aus data.json aufnehmen. alle=True nimmt auch Orte auf, deren Termine schon lat/lon haben
    (zum Abgleich der Koordinaten aus dem Bestand), ohne Obergrenze."""
    data = json.loads(Path(pfad).read_text(encoding="utf-8"))
    mitten = veedel_mitten()
    orte = lade()
    bekannt = {o["place"] for o in orte}
    neu = 0
    for e in list(data.get("events") or []):
        place = sauber(e.get("place") or "")
        if not alle and e.get("lat") is not None and e.get("lon") is not None:
            continue
        if place in bekannt or not place_ok(place):
            continue
        veedel = sauber(e.get("veedel") or "")
        if veedel not in mitten:
            veedel = ""
        if not alle and neu >= MAX_NEU:
            print(f"Grenze {MAX_NEU} erreicht, Rest beim nächsten Mal.")
            break
        orte.append({"place": place, "veedel": veedel, "versuche": 0})
        bekannt.add(place)
        neu += 1
    speichere(orte)
    schreibe_out(orte)
    print(f"{neu} neue Orte aufgenommen, {sum(1 for o in orte if o.get('lat') is None)} offen, {len(orte)} gesamt.")
    return 0


STRASSE = re.compile(r"[A-Za-zÄÖÜäöüß][^,]*?\s\d+[a-z]?\b")


def _lang(t: str) -> str:
    t = re.sub(r"(?<=[a-zäöüß])str\.?(?=\s|$)", "straße", t)
    return re.sub(r"\bStr\.?(?=\s|$)", "Straße", t)


STRWORT = re.compile(r"((?:[A-ZÄÖÜ][\wäöüß-]*\s(?:Straße|Str\.|Weg|Platz|Allee|Ufer|Ring|Wall|Damm|Gasse)"
                     r"|[A-ZÄÖÜ][\wäöüß-]*(?:straße|str\.|weg|platz|allee|ring|gasse|ufer|wall|damm|gürtel|-Platz|-Straße|-Weg|-Allee|-Ufer))"
                     r"(?:\s\d+[a-z]?)?)")
VORSATZ = re.compile(r"^(Start an der|Start am|Treffpunkt|Treffpunkt am|Im|Am|An der)\s+", re.I)


def anfragen(place: str, veedel: str) -> list[str]:
    teile = [VORSATZ.sub("", t.strip()) for t in place.replace("–", "-").split(",") if t.strip()]
    teile = [t for t in teile if t]
    stadt = veedel if veedel in UMLAND else "Köln"
    ort = f"{veedel}, Köln" if veedel and veedel not in UMLAND else stadt
    out = []
    for t in teile:
        m = STRASSE.search(t)
        if m and not re.match(r"^\d", t) and m.group(0) == t:
            out += [f"{t}, {stadt}", f"{_lang(t)}, {ort}"]
            break
    for t in teile:
        if t == veedel:
            continue
        erst = re.split(r"\s*/\s*|\s+Ecke\s+", t)[0]
        ws = [w.strip() for w in STRWORT.findall(erst)]
        if ws:
            w = next((x for x in ws if re.search(r"\d", x)), ws[-1])
            out.append(f"{_lang(w)}, {ort}")
            break
    if teile:
        out.append(f"{teile[0]}, {stadt}")
    if len(teile) > 1:
        out.append(f"{teile[0]}, {teile[1]}, {stadt}")
    seen, uniq = set(), []
    for q in out:
        if q not in seen:
            seen.add(q)
            uniq.append(q)
    return uniq[:4]


def suche() -> int:
    import requests
    from .fetch import USER_AGENT

    mitten = veedel_mitten()
    orte = lade()
    sess = requests.Session()
    sess.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "de"})
    n = gefunden = 0
    for o in orte:
        if o.get("lat") is not None or o.get("versuche", 0) >= MAX_VERSUCHE:
            continue
        treffer, netzfehler = None, False
        for q in anfragen(o["place"], o.get("veedel", "")):
            if n >= MAX_SUCHE:
                break
            n += 1
            time.sleep(1.1)
            try:
                r = sess.get(NOMINATIM, params={"q": q, "format": "jsonv2", "limit": 3, "countrycodes": "de",
                                               "viewbox": "6.55,51.15,7.35,50.68", "bounded": 1}, timeout=30)
                r.raise_for_status()
                res = r.json()
            except Exception as exc:  # Netz, Sperre: beim nächsten Lauf erneut
                print(f"Fehler bei {q!r}: {exc}")
                netzfehler = True
                continue
            for x in res:
                lat, lon = float(x["lat"]), float(x["lon"])
                if plausibel(lat, lon, o.get("veedel", ""), mitten):
                    treffer = (round(lat, 5), round(lon, 5))
                    break
            if treffer:
                break
        if treffer:
            o.update({"lat": treffer[0], "lon": treffer[1], "quelle": "osm", "stand": heute()})
            o.pop("versuche", None)
            o.pop("grund", None)
            gefunden += 1
        elif n < MAX_SUCHE and not netzfehler:  # an outage says nothing about the place
            o["versuche"] = o.get("versuche", 0) + 1
            o["grund"] = "kein passender Treffer nahe " + (o.get("veedel") or "Köln")
        if n >= MAX_SUCHE:
            break
    speichere(orte)
    schreibe_out(orte)
    offen = sum(1 for o in orte if o.get("lat") is None)
    print(f"{n} Anfragen, {gefunden} gefunden, {offen} offen.")
    return 0


def schreibe_out(orte: list[dict]) -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    data = {"stand": heute(), "quelle": "© OpenStreetMap-Mitwirkende (ODbL)",
            "orte": {o["place"]: [o["lat"], o["lon"]] for o in orte if o.get("lat") is not None}}
    try:  # "stand" alone is no change (keeps the working copy clean)
        if json.loads(OUT.read_text(encoding="utf-8")).get("orte") == data["orte"]:
            return
    except (OSError, ValueError, AttributeError):
        pass
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")


def pruefe() -> int:
    mitten = veedel_mitten()
    fehler = []
    seen = set()
    for o in lade():
        p = o.get("place", "")
        if not place_ok(p):
            fehler.append(f"ungültiger Ort: {p!r}")
        if p in seen:
            fehler.append(f"doppelt: {p}")
        seen.add(p)
        if o.get("lat") is not None:
            if not plausibel(float(o["lat"]), float(o["lon"]), o.get("veedel", ""), mitten):
                fehler.append(f"zu weit vom Stadtteil: {p}")
    for f in fehler:
        print("FEHLER:", f)
    if not fehler:
        schreibe_out(lade())
        print("OK")
    return 1 if fehler else 0


# ---------- Straßen ----------

def vereinfache(pts: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Douglas-Peucker (Koordinaten in Grad, für kleine Gebiete ausreichend)."""
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (y1, x1), (y2, x2) = pts[a], pts[b]
        dx, dy = x2 - x1, y2 - y1
        norm = math.hypot(dx, dy) or 1e-12
        best, idx = 0.0, None
        for i in range(a + 1, b):
            y, x = pts[i]
            d = abs(dy * (x - x1) - dx * (y - y1)) / norm
            if d > best:
                best, idx = d, i
        if idx is not None and best > tol:
            keep[idx] = True
            stack += [(a, idx), (idx, b)]
    return [p for p, k in zip(pts, keep) if k]


KLASSE = {"motorway": "a", "trunk": "b", "primary": "b", "secondary": "c", "tertiary": "d"}


def strassen() -> int:
    import requests
    from .fetch import USER_AGENT

    s, w, n, e = BBOX
    q = (f'[out:json][timeout:180];way["highway"~"^(motorway|trunk|primary|secondary|tertiary)$"]'
         f'({s},{w},{n},{e});out tags geom;')
    daten = None
    for versuch, url in enumerate(OVERPASS * 2):
        try:
            r = requests.post(url, data={"data": q}, headers={"User-Agent": USER_AGENT}, timeout=240)
            r.raise_for_status()
            daten = r.json()
            if not daten.get("elements"):
                raise ValueError("leere Antwort")
            break
        except Exception as exc:
            print(f"Overpass {url}: {exc}")
            daten = None
            time.sleep(10 * (versuch + 1))
    if daten is None:
        print("Straßen nicht geladen.")
        return 1
    feats = []
    for way in daten.get("elements", []):
        geom = way.get("geometry") or []
        tags = way.get("tags") or {}
        k = KLASSE.get(tags.get("highway"))
        if not k or len(geom) < 2:
            continue
        pts = vereinfache([(g["lat"], g["lon"]) for g in geom], 0.00008)
        props = {"k": k}
        if tags.get("name"):
            props["n"] = tags["name"][:60]
        if tags.get("ref"):
            props["r"] = tags["ref"][:20]
        feats.append({"type": "Feature", "properties": props, "geometry": {
            "type": "LineString", "coordinates": [[round(x, 5), round(y, 5)] for y, x in pts]}})
    STRASSEN.parent.mkdir(parents=True, exist_ok=True)
    out = {"type": "FeatureCollection", "stand": heute(), "quelle": "© OpenStreetMap-Mitwirkende (ODbL)",
           "features": feats}
    STRASSEN.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"{len(feats)} Straßenabschnitte, {STRASSEN.stat().st_size // 1024} KB.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scraper.orte")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sammeln")
    s.add_argument("data")
    s.add_argument("--alle", action="store_true", help="auch Orte mit vorhandenen Koordinaten aufnehmen")
    sub.add_parser("suche")
    sub.add_parser("strassen")
    sub.add_parser("pruefe")
    a = ap.parse_args(argv)
    if a.cmd == "sammeln":
        return sammeln(a.data, a.alle)
    if a.cmd == "suche":
        return suche()
    if a.cmd == "strassen":
        return strassen()
    return pruefe()


if __name__ == "__main__":
    sys.exit(main())
