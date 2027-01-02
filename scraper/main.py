"""Nightly fetch of all sources -> out/ (texts, events, status, daily summary, weather).

Run:  python -m scraper.main [--nur ID[,ID]] [--commit-msg-file PATH]
      python -m scraper.main --nachholen     # only the sources that failed earlier this night
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo

import yaml

from . import details, extract, nachholen, wetter
from .fetch import Fetcher

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Europe/Berlin")
SECTION = re.compile(r"^## Quelle: (\S+)\s*$")
HEUTE_BUDGET = 21_000  # bytes for the "changed" lines of heute.md (the rest adds about 8 KB)
MONATE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember"]
WOCHENTAG = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
DAUERFEHLER_TAGE = 3  # a source failing this many days in a row is listed separately
LEER_TAGE = 14  # the same for a source that answers but never has any content (e.g. a weekly PDF)
SELTEN_TAGE = 7  # locked-out sources (field "selten"): one attempt per week
# Lines that change daily on many sites without carrying information (applied to every source).
GLOBAL_IGNORE = [re.compile(p, re.IGNORECASE) for p in (
    r"^\d[\d.]*\s+(Veranstaltungen|Events|Termine|Ergebnisse|Treffer|Einträge)(\s+gefunden)?\.?$",
    r"^(\[)?(X/Twitter|Twitter|Facebook|Instagram|YouTube|WhatsApp|LinkedIn|Pinterest|TikTok|Threads|Mastodon)"
    r"(\]\([^)]*\))?$",
    r"^(Seite\s+)?\d+\s+(von|/)\s+\d+$",
    r"^(Comments?|Kommentare?|URL|Link|E-?Mail|Teilen|Share|Drucken|Print|Weiterlesen|Mehr lesen|Mehr erfahren)$",
    r"^(Treffer|Ergebnisse|Einträge)\s+\d+\s*[–-]\s*\d+\s+von\s+\d+$",
    r"^Veranstaltungen\s+(für|vom|von)\s+.{5,40}\s+bis\s+.{5,40}\d{4}$",
    r"^(zuletzt\s+|letzte\s+)?(aktualisiert|aktualisierung|geändert|änderung|Stand)(\s+am)?:?\s+\d{1,2}\.\d{1,2}\.\d{2,4}(\s+\d{1,2}:\d{2}(\s+Uhr)?)?$",
)]
RESERVED_HOST = re.compile(r"(^|\.)(example|test|invalid|localhost)$|(^|\.)example\.(com|org|net)$|^localhost$|"
                           r"^\d+\.\d+\.\d+\.\d+$", re.IGNORECASE)


def is_placeholder(url: str) -> bool:
    """Test/placeholder addresses must never be fetched by the real run."""
    return bool(RESERVED_HOST.search((urlsplit(url).hostname or "")))


# ======================================================================= helpers
def now_local() -> datetime:
    return datetime.now(TZ).replace(second=0, microsecond=0)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def with_param(url: str, key: str, value) -> str:
    p = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != key] + [(key, str(value))]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))


def parse_sections(md: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    cur = None
    for line in md.splitlines():
        m = SECTION.match(line)
        if m:
            cur = m.group(1)
            sections[cur] = []
        elif cur is not None and line.strip():
            sections[cur].append(line)
    return sections


def body_lines(md: str) -> set[str]:
    return {l for lines in parse_sections(md).values() for l in lines}


# ======================================================================= per URL
class Section:
    def __init__(self, url: str):
        self.url = url
        self.lines: list[str] = []
        self.events: list[dict] = []
        self.status: int | None = None
        self.bytes = 0
        self.error: str | None = None
        self.blocked = False
        self.empty = False  # e.g. weekly PDF not (yet) published -> not an error
        self.hints: list[str] = []
        self.pdf_links: list[str] = []
        self.follow_links: list[str] = []  # e.g. newest blog post linked from a homepage

    def info(self) -> dict:
        d = {"url": self.url, "http_status": self.status, "bytes": self.bytes, "zeilen": len(self.lines),
             "termine": len(self.events)}
        if self.error:
            d["fehler"] = self.error
        if self.blocked:
            d["blocked"] = True
        if self.empty:
            d["leer"] = True
        if self.hints:
            d["hinweise"] = self.hints
        return d


def compile_ignore(src: dict) -> list[re.Pattern]:
    return GLOBAL_IGNORE + [re.compile(p, re.IGNORECASE) for p in src.get("ignoriere", []) or []]


MAX_MB = 20  # upper bound for the source option max_mb
MD_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")


def fetch_one(f: Fetcher, url: str, opts: dict, ignore) -> Section:
    sec = Section(url)
    typ = opts.get("typ", "html")
    if opts.get("js"):
        r = f.render(url, opts.get("js_klick"), int(opts.get("js_klick_max", 3)))
    else:
        grenze = {"max_bytes": min(int(opts["max_mb"]), MAX_MB) * 1024 * 1024} if opts.get("max_mb") else {}
        r = f.get(url, "pdf" if typ == "pdf" else "html", **grenze)
    sec.status, sec.bytes = r.status, len(r.content)
    if not r.ok:
        sec.error, sec.blocked = r.error, r.blocked
        return sec
    try:
        if r.ctype in ("application/pdf", "application/x-pdf"):
            sec.lines, h = extract.pdf_to_lines(r.content, ignore)
            sec.hints += h
        else:
            sec.lines, sec.events, h = extract.html_to_lines(r.content, r.final_url, opts.get("selector"), ignore,
                                                                 bool(opts.get("doppelt")))
            for o in (o for e in sec.events for o in e.get("offers") or []):
                o.pop("availability", None)  # only for the ticket check; would show up as a daily change
            sec.hints += h
        if opts.get("ab") or opts.get("bis"):
            sec.lines, h = extract.cut(sec.lines, opts.get("ab"), opts.get("bis"))
            sec.hints += h
        if (tl := opts.get("termine_aus_links")) is not None:
            sec.events += extract.events_from_links(sec.lines, opts["heute"], float(tl.get("umkreis_km", 15)),
                                                    int(tl.get("tage", 92)), tl.get("ohne"))
        if opts.get("folge_pdf") and r.ctype.startswith("text/html"):
            pat = re.compile(opts["folge_pdf"], re.IGNORECASE)
            sec.pdf_links = [u for u in extract.links_matching(r.content, r.final_url, pat)
                             if u.lower().split("?")[0].endswith(".pdf")][:2]
        fl = opts.get("folge_link")
        if fl:
            # Links from the cleaned page text (menus, header and footer are already gone), in page order.
            url_pat = re.compile(fl["muster"], re.IGNORECASE)
            text_pat = re.compile(fl["text"], re.IGNORECASE) if fl.get("text") else None
            host = urlsplit(r.final_url).netloc
            found: list[str] = []
            for line in sec.lines:
                for text, u in MD_LINK.findall(line):
                    if (u in found or urlsplit(u).netloc != host or u.rstrip("/") == r.final_url.rstrip("/")
                            or not url_pat.search(u) or (text_pat and not text_pat.search(text))):
                        continue
                    found.append(u)
            sec.follow_links = found[:int(fl.get("max", 1))]
    except Exception as exc:  # parser trouble on hostile/broken input: report, don't crash
        sec.error = f"Parserfehler: {type(exc).__name__}"
    if not sec.error and not sec.lines and not sec.events:
        sec.error = "kein Text gefunden (evtl. JavaScript-Seite -> js: true)"
    return sec


def fetch_paged(f: Fetcher, url: str, opts: dict, ignore) -> Section:
    pg = opts["paginate"]
    param, step, maxp = pg.get("param", "start"), int(pg.get("step", 20)), int(pg.get("max_seiten", 10))
    first = fetch_one(f, url, opts, ignore)
    if first.error:
        return first
    seen = set(first.lines)
    for i in range(1, maxp):
        sec = fetch_one(f, with_param(url, param, i * step), opts, ignore)
        new = [l for l in sec.lines if l not in seen] if not sec.error else []
        if not new:
            break
        first.lines += new
        seen.update(new)
        first.events += [e for e in sec.events if e not in first.events]
        first.bytes += sec.bytes
    else:
        first.hints.append(f"Seitenlimit {maxp} erreicht")
    return first


NIPPES_PDF = re.compile(r"Freizeitkalender_(\d{1,2})_([A-Za-zä]+)_(\d{4})\.pdf$", re.IGNORECASE)


def nippes_editions(html: bytes, base_url: str, today: date) -> list[str]:
    """The newest editions linked on the list page (at most 2, not older than 3 weeks)."""
    monday = today - timedelta(days=today.weekday())
    found = []
    for u in extract.links_matching(html, base_url, NIPPES_PDF):
        m = NIPPES_PDF.search(u)
        try:
            d = date(int(m.group(3)), MONATE.index(m.group(2).capitalize()) + 1, int(m.group(1)))
        except ValueError:
            continue
        if d >= monday - timedelta(days=21):
            found.append((d, u))
    return [u for _, u in sorted(found, reverse=True)[:2]]


# ======================================================================= per source
def process(f: Fetcher, src: dict, today: date, old_md: str) -> tuple[list[Section], str | None]:
    """Return sections (in order) and an optional source-level hint."""
    ignore = compile_ignore(src)
    base_opts = {k: src[k] for k in ("selector", "js", "js_klick", "js_klick_max", "typ", "ab", "bis", "doppelt",
                                     "folge_pdf", "folge_link", "termine_aus_links", "max_mb") if k in src}
    base_opts["heute"] = today
    per_url = ("selector", "ab", "bis", "folge_pdf", "folge_link", "termine_aus_links", "max_mb")
    hint = None

    if src.get("typ") == "nippes_pdf":
        liste = Section(src["url"])
        r = f.get(src["url"], "html")
        liste.status = r.status
        if not r.ok:
            liste.error, liste.blocked = r.error, r.blocked
            return [liste], None
        secs = [fetch_one(f, u, {"typ": "pdf"}, ignore) for u in nippes_editions(r.content, r.final_url, today)]
        if not secs:
            liste.empty = True
            return [liste], "keine Ausgabe der letzten drei Wochen verlinkt"
        return secs, hint

    entries: list[tuple[str, dict]] = [(src["url"], base_opts)]
    for e in src.get("urls", []) or []:
        if isinstance(e, str):
            entries.append((e, {k: v for k, v in base_opts.items() if k not in per_url}))
        else:
            opts = {k: v for k, v in base_opts.items() if k not in per_url}
            opts.update({k: v for k, v in e.items() if k != "url"})
            entries.append((e["url"], opts))

    secs = []
    for url, opts in entries:
        s = fetch_paged(f, url, opts, ignore) if opts.get("paginate") else fetch_one(f, url, opts, ignore)
        secs.append(s)
        for pdf in s.pdf_links:
            if pdf not in [x.url for x in secs]:
                secs.append(fetch_one(f, pdf, {"typ": "pdf"}, ignore))
        for link in s.follow_links:
            if link not in [x.url for x in secs] and link not in [e[0] for e in entries]:
                secs.append(fetch_one(f, link, {}, ignore))
    return secs, hint


def render_md(src: dict, sections: list[tuple[str, list[str]]]) -> str:
    out = [f"# {src['name']} ({src['id']})", ""]
    for url, lines in sections:
        out.append(f"## Quelle: {url}")
        out.extend(lines)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


# ======================================================================= heute.md
def fmt_date(s: str | None) -> str:
    if not s:
        return "?"
    try:
        if len(s) <= 10:
            d = date.fromisoformat(s)
            return f"{WOCHENTAG[d.weekday()]} {d.day:02d}.{d.month:02d}.{d.year}"
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo:
            dt = dt.astimezone(TZ)
        return f"{WOCHENTAG[dt.weekday()]} {dt.day:02d}.{dt.month:02d}.{dt.year} {dt:%H:%M}"
    except ValueError:
        return s


def fmt_event(e: dict) -> str:
    when = fmt_date(e["startDate"]) if e.get("startDate") else (
        "bis " + fmt_date(e["endDate"][:10]) if e.get("endDate") else "?")
    parts = [when, e["name"]]
    loc = e.get("location") or {}
    if loc:
        parts.append(", ".join(x for x in [loc.get("name"), loc.get("address")] if x))
    for o in (e.get("offers") or [])[:1]:
        if o.get("price") not in (None, ""):
            parts.append(f"{o.get('price')} {o.get('priceCurrency', '')}".strip())
    for k in ("typicalAgeRange", "audience"):
        if e.get(k):
            parts.append(e[k])
    if e.get("eventStatus") and e["eventStatus"] != "EventScheduled":
        parts.append(e["eventStatus"])
    line = " – ".join(p for p in parts if p)
    if e.get("url"):
        line += f" – [Details]({e['url']})"
    return ("- " + extract.MARK if e.get("kinder") else "- ") + line


def is_marked(line: str) -> bool:
    return extract.MARK in line[:6]


def changed_body(r: dict) -> list[str]:
    new_ev, new_lines = r["neue_termine"], r["neue_zeilen"]
    body: list[str] = []
    if new_ev:
        body.append(f"Neue Termine ({len(new_ev)}):")
        body += [fmt_event(e) for e in sorted(new_ev, key=lambda e: e.get("startDate") or e.get("endDate") or "")]
    if new_lines:
        marked = [l for l in new_lines if l.startswith(extract.MARK)]
        rest = [l for l in new_lines if not l.startswith(extract.MARK)]
        body.append(f"Neue Zeilen ({len(new_lines)}, davon {len(marked)} {extract.MARK.strip()}):")
        body += ["  " + l for l in marked + rest]
    return body or ["Nur Zeilen entfallen/umsortiert, nichts Neues."]


def share_budget(bodies: dict[str, list[str]], budget: int) -> dict[str, set[int]]:
    """Which lines of each source are shown. Headings always, then all lines with a kids keyword (in
    turns, so that one long source does not push out the others), then the rest in the same way."""
    shown = {k: {i for i, l in enumerate(b) if i == 0 or l.startswith("Neue Zeilen (")} for k, b in bodies.items()}
    left = budget - sum(len(bodies[k][i].encode("utf-8")) + 1 for k in bodies for i in shown[k])
    for want in (True, False):
        queues = {k: [i for i, l in enumerate(b) if i not in shown[k] and is_marked(l) == want]
                  for k, b in bodies.items()}
        while any(queues.values()):
            for k, q in queues.items():
                if not q:
                    continue
                size = len(bodies[k][q[0]].encode("utf-8")) + 1
                if size > left:
                    q.clear()
                    continue
                left -= size
                shown[k].add(q.pop(0))
    return shown


def build_heute(stand: datetime, results: list[dict], wetter_err: str | None, sources: dict,
                extra: dict | None = None) -> str:
    cnt = {k: sum(1 for r in results if r["status"] == k) for k in ("ok", "teilweise", "fehler", "blocked", "skip")}
    changed = [r for r in results if r.get("geaendert") and r["status"] in ("ok", "teilweise")]
    lines = [
        f"STAND: {stand:%Y-%m-%dT%H:%M}",
        f"# Pänz-Quellen – Abruf {stand:%d.%m.%Y %H:%M}",
        "",
        f"Quellen: {len(results)} | ok: {cnt['ok'] + cnt['teilweise']} | geändert: {len(changed)} | "
        f"Fehler: {cnt['fehler'] + cnt['teilweise']} | blockiert: {cnt['blocked']} | übersprungen: {cnt['skip']}",
        f"Wetter: {'ok (out/wetter.json)' if not wetter_err else 'FEHLER: ' + wetter_err + ' (alter Stand bleibt)'}",
        f"Legende: {extract.MARK.strip()} = Kleinkind-Stichwort gefunden (nur Markierung, nichts gefiltert). "
        "Volltext je Quelle: out/quellen/<id>.md, Termine: out/quellen/<id>.events.json",
    ]
    if extra:
        lines.append(
            f"Detailseiten: {extra.get('details', 0)} neu geladen (out/details/index.json: URL -> Datei) | "
            f"Ticketstatus: {extra.get('tickets', 0)} Seiten (out/tickets.json) | "
            f"Veranstalter-Kandidaten: {extra.get('kandidaten', 0)} neu (out/kandidaten.md)")
        if extra.get("tickets_abgelaufen"):
            lines.append("Abgelaufene Ticketseiten (nicht mehr geprüft, bitte aus config/tickets.yml entfernen): "
                         + ", ".join(extra["tickets_abgelaufen"]))
        if extra.get("nachgeholt"):
            lines.append("Ausgefallene Quellen erneut versucht: " + "; ".join(extra["nachgeholt"]))
        if extra.get("fehler"):
            lines.append(f"Zusatzschritte abgebrochen: {extra['fehler']}")
    lines.append("")
    if changed:
        lines.append("## Geändert (nur neue Zeilen/Termine gegenüber dem letzten erfolgreichen Abruf)")
        quiet = [r for r in changed if not r.get("erstabruf") and not r.get("neue_termine")
                 and not r.get("neue_zeilen") and not r.get("hinweis")]
        loud = [r for r in changed if r not in quiet]
        if quiet:
            lines += ["Nur Zeilen entfallen oder umsortiert, nichts Neues: " + ", ".join(r["id"] for r in quiet), ""]
        bodies = {r["id"]: changed_body(r) for r in loud if not r.get("erstabruf")}
        shown_idx = share_budget(bodies, HEUTE_BUDGET)
        for r in loud:
            block = [f"### {sources[r['id']]['name']} (`{r['id']}`)"]
            if r.get("erstabruf"):
                block.append(f"Erstabruf: {r['zeilen']} Zeilen, {r['termine']} Termine (kein Vergleich möglich).")
                lines += block + [""]
                continue
            if r.get("hinweis"):
                block.append(f"_Hinweis: {r['hinweis']}_")
            body, keep = bodies[r["id"]], shown_idx[r["id"]]
            shown = [l for i, l in enumerate(body) if i in keep]
            rest = [l for i, l in enumerate(body) if i not in keep]
            if rest:
                shown.append(f"  … +{len(rest)} weitere (davon {sum(map(is_marked, rest))} {extract.MARK.strip()}), "
                             f"siehe out/quellen/{r['id']}.md")
            lines += block + shown + [""]
    unchanged = [r["id"] for r in results if r["status"] in ("ok", "teilweise") and not r.get("geaendert")]
    if unchanged:
        lines += ["## Unverändert", ", ".join(unchanged), ""]
    probs = [r for r in results if r["status"] in ("fehler", "blocked", "teilweise", "skip")]
    hints = [r for r in results if r.get("hinweis") and r["status"] == "ok" and not r.get("geaendert")]
    if probs or hints:
        lines.append("## Fehler, Sperren, Hinweise")
        for r in probs:
            seit = f" (seit {r['fehler_seit']})" if r.get("fehler_seit") else ""
            lines.append(f"- `{r['id']}`: {r['status']}{seit} – {r.get('fehler') or r.get('hinweis') or ''}".rstrip(" –"))
        for r in hints:
            lines.append(f"- `{r['id']}`: Hinweis – {r['hinweis']}")
        lines.append("")
    dauer = [r for r in results if (r.get("fehler_tage") or 0) >= DAUERFEHLER_TAGE]
    leer = []
    for r in results:
        if r.get("leer_seit"):
            tage = (stand.date() - date.fromisoformat(r["leer_seit"])).days + 1
            if tage >= LEER_TAGE:
                leer.append((r, tage))
    if dauer or leer:
        lines.append(f"## Dauerfehler (mindestens {DAUERFEHLER_TAGE} Tage in Folge ohne Erfolg)")
        for r in dauer:
            neu = " – NEU" if r["fehler_tage"] == DAUERFEHLER_TAGE else ""
            lines.append(f"- `{r['id']}`: {r['fehler_tage']} Tage, seit {r['fehler_seit']}{neu}")
        for r, tage in leer:
            neu = " – NEU" if tage == LEER_TAGE else ""
            lines.append(f"- `{r['id']}`: erreichbar, aber {tage} Tage ohne Inhalt, seit {r['leer_seit']}{neu}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ======================================================================= main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--nur", help="nur diese IDs (kommagetrennt), zum Testen")
    ap.add_argument("--nachholen", action="store_true", help="nur die in dieser Nacht ausgefallenen Quellen erneut")
    ap.add_argument("--commit-msg-file")
    ap.add_argument("--ohne-wetter", action="store_true")
    ap.add_argument("--ohne-extras", action="store_true", help="keine Detailseiten/Tickets/Kandidaten")
    ap.add_argument("--root", help="Arbeitsordner mit config/ und out/ (für Tests; Standard: das Repo)")
    ap.add_argument("--config", default="config/quellen.yml", help="Quellenliste relativ zum Arbeitsordner")
    ap.add_argument("--ausgabe", default="out", help="Ausgabeordner relativ zum Arbeitsordner")
    args = ap.parse_args(argv)
    return run(args, Fetcher())


def fetch_source(f: Fetcher, src: dict, prev: dict, today: date, tag: date, QDIR: Path) -> dict:
    """Fetch one source, update its files and return its result. tag = the day this night counts for."""
    sid = src["id"]
    r = {"id": sid, "url": src["url"], "abgerufen_um": f"{now_local():%Y-%m-%dT%H:%M}",
         "letzter_erfolg": prev.get("letzter_erfolg"), "sha256": prev.get("sha256"),
         "geaendert": False, "fehler": None}
    all_urls = [src["url"]] + [e if isinstance(e, str) else e["url"] for e in src.get("urls", []) or []]
    # "selten": known to be locked out; noted, but only tried again on Mondays (or when a Monday was missed)
    ruht = False
    if src.get("selten"):
        ruht = tag.weekday() != 0 and not details._older(prev.get("selten_versuch"), SELTEN_TAGE - 1, tag)
        r["selten_versuch"] = prev.get("selten_versuch") if ruht else tag.isoformat()
    if src.get("skip") or ruht or any(is_placeholder(u) for u in all_urls):
        r.update(status="skip", hinweis=str(src.get("skip") or (ruht and f"{src['selten']}; wird montags erneut geprüft")
                                            or "Platzhalter-Adresse, nicht abgerufen"),
                 http_status=None, bytes=0)
        print(f"[skip]    {sid}")
        return r
    md_path, ev_path = QDIR / f"{sid}.md", QDIR / f"{sid}.events.json"
    old_md = md_path.read_text(encoding="utf-8") if md_path.exists() else ""
    old_sections = parse_sections(old_md)
    try:
        secs, hint = process(f, src, today, old_md)
    except Exception as exc:  # one broken source must never stop the others
        kaputt = Section(src["url"])
        kaputt.error = f"interner Fehler: {type(exc).__name__}"
        secs, hint = [kaputt], None

    good = [s for s in secs if not s.error and not s.empty]
    bad = [s for s in secs if s.error]
    r["urls"] = [s.info() for s in secs]
    r["http_status"] = secs[0].status if secs else None
    r["bytes"] = sum(s.bytes for s in secs)
    if hint:
        r["hinweis"] = hint
    if bad:
        r["fehler"] = "; ".join(f"{s.url}: {s.error}" for s in bad)

    if not good:
        if bad:
            r["status"] = "blocked" if all(s.blocked for s in bad) else "fehler"
        else:  # only empty sections (weekly PDF missing): keep last good state
            r["status"] = "ok"
            r["leer_seit"] = prev.get("leer_seit") or today.isoformat()
        print(f"[{r['status']:8}] {sid}: {r.get('fehler') or hint}")
        return r

    # Build new text: good sections fresh, failed ones from the last good state.
    out_sections = []
    for s in secs:
        if s.empty:
            continue
        if s.error:
            if s.url in old_sections:
                out_sections.append((s.url, old_sections[s.url]))
            continue
        out_sections.append((s.url, s.lines))
    md = render_md(src, out_sections)
    # Events: fresh from good sections; for failed sections keep the last good ones.
    old_events = read_json(ev_path, [])
    failed_urls = {s.url for s in bad}
    events, seen_keys = [], set()
    candidates = [dict(e, quelle=s.url) for s in good for e in s.events]
    candidates += [e for e in old_events if e.get("quelle") in failed_urls]
    for e in candidates:
        k = extract.event_key(e)
        if k not in seen_keys:
            seen_keys.add(k)
            events.append(e)
    events.sort(key=lambda e: (e.get("startDate") or e.get("endDate") or "", e["name"]))

    new_sha = sha(md + json.dumps(events, ensure_ascii=False, sort_keys=True))
    r["status"] = "teilweise" if bad else "ok"
    r["zeilen"] = sum(len(l) for _, l in out_sections)
    r["termine"] = len(events)
    r["geaendert"] = new_sha != prev.get("sha256")
    r["erstabruf"] = not prev.get("sha256") or not old_md
    if r["geaendert"]:
        old_lines = body_lines(old_md)
        r["neue_zeilen"] = [l for _, ls in out_sections for l in ls if l not in old_lines]
        old_keys = {extract.event_key(e) for e in old_events}
        r["neue_termine"] = [e for e in events if extract.event_key(e) not in old_keys]
        md_path.write_text(md, encoding="utf-8")
        if events:
            write_json(ev_path, events)
        elif ev_path.exists():
            ev_path.unlink()
    r["sha256"] = new_sha
    r["letzter_erfolg"] = r["abgerufen_um"]
    print(f"[{r['status']:8}] {sid}: {r['zeilen']} Zeilen, {r['termine']} Termine"
          f"{', geändert' if r['geaendert'] else ''}{' | ' + r['fehler'] if r['fehler'] else ''}")
    return r


def merge(alt: dict, neu: dict) -> dict:
    """Result of a second attempt on top of the first one of the same night."""
    if neu["status"] in ("fehler", "blocked"):
        return {**alt, "fehler": neu["fehler"]} if alt["status"] == neu["status"] else alt
    for k in ("neue_zeilen", "neue_termine"):
        vorher = alt.get(k) or []
        zusammen = vorher + [x for x in neu.get(k) or [] if x not in vorher]
        if zusammen or neu.get("geaendert"):
            neu[k] = zusammen
    neu["geaendert"] = bool(neu.get("geaendert") or alt.get("geaendert"))
    neu["erstabruf"] = bool(neu.get("erstabruf") or alt.get("erstabruf"))
    neu.setdefault("neue_zeilen", [])
    neu.setdefault("neue_termine", [])
    return neu


def run(args, f, stand: datetime | None = None) -> int:
    root = Path(args.root).resolve() if args.root else ROOT
    CONFIG = root / (getattr(args, "config", None) or "config/quellen.yml")
    OUT = root / (getattr(args, "ausgabe", None) or "out")
    QDIR = OUT / "quellen"

    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    sources = {s["id"]: s for s in cfg["quellen"]}
    ids = [i for i in sources if not args.nur or i in args.nur.split(",")]
    QDIR.mkdir(parents=True, exist_ok=True)
    old_status = {r["id"]: r for r in read_json(OUT / "status.json", {}).get("quellen", [])}

    jetzt = stand = stand or now_local()
    lauf: dict = {}
    if getattr(args, "nachholen", False):
        lauf = read_json(OUT / "lauf.json", {})
        if not nachholen.noetig(lauf, jetzt):
            print("Nichts nachzuholen.")
            f.close()
            if args.commit_msg_file:
                Path(args.commit_msg_file).write_text("Nachgeholt: nichts\n", encoding="utf-8")
            return 0
        ids = [i for i in nachholen.fehlende(lauf) if i in sources]
        stand = datetime.fromisoformat(lauf["stand"]).replace(tzinfo=TZ)  # the night keeps its STAND
    today, tag = stand.date(), nachholen.abruftag(stand)
    results = []
    extra: dict = {}
    try:
        for sid in ids:
            results.append(fetch_source(f, sources[sid], old_status.get(sid, {}), today, tag, QDIR))

        wetter_err = lauf.get("wetter_fehler")
        if not args.ohne_wetter and (not lauf or wetter_err):
            w, wetter_err = wetter.fetch(f, today)
            if w:
                write_json(OUT / "wetter.json", w)
            print(f"[wetter]  {'ok' if w else wetter_err}")

        if not args.ohne_extras:
            try:
                extra.update(details.run_details(f, results, sources, OUT, jetzt, root, bool(lauf)))
                if not lauf:  # a second list would replace the first; new candidates wait for the next night
                    extra.update(details.run_kandidaten(sources, OUT, stand))
            except Exception as exc:  # extras must never break the main fetch
                extra["fehler"] = type(exc).__name__
            print(f"[extras]  {extra}")
    finally:
        f.close()

    for r in results:  # how long has a source been failing?
        prev = old_status.get(r["id"], {})
        if r["status"] in ("fehler", "blocked"):
            r["fehler_seit"] = prev.get("fehler_seit") or today.isoformat()
            try:
                r["fehler_tage"] = (today - date.fromisoformat(r["fehler_seit"])).days + 1
            except ValueError:
                r["fehler_seit"], r["fehler_tage"] = today.isoformat(), 1

    if lauf:
        neu = {r["id"]: r for r in results}
        results = [merge(r, neu[r["id"]]) if r["id"] in neu else r for r in lauf["results"] if r["id"] in sources]
        geholt = [r["id"] for r in results if r["id"] in neu and r["status"] == "ok"]
        for k in ("details", "details_fehler"):
            extra[k] = extra.get(k, 0) + lauf.get("extra", {}).get(k, 0)
        extra = {**lauf.get("extra", {}), **extra}
        extra["nachgeholt"] = lauf.get("extra", {}).get("nachgeholt", []) + [
            f"{jetzt:%H:%M} Uhr: {len(geholt)} von {len(neu)} Quellen" + (f" ({', '.join(geholt)})" if geholt else "")]

    # keep entries of sources not processed in this run (--nur)
    done = {r["id"] for r in results}
    keep = [v for k, v in old_status.items() if k not in done and k in sources]
    if not args.nur and not args.ohne_extras:
        write_json(OUT / "lauf.json", {"stand": f"{stand:%Y-%m-%dT%H:%M}", "versuche": lauf.get("versuche", -1) + 1,
                                       "wetter_fehler": wetter_err, "extra": extra, "results": results})
    heute = build_heute(stand, results, wetter_err, sources, extra)
    (OUT / "heute.md").write_text(heute, encoding="utf-8")
    status_rows = []
    for r in results + keep:
        status_rows.append({k: v for k, v in r.items() if k not in ("neue_zeilen", "neue_termine", "erstabruf")})
    status_rows.sort(key=lambda r: list(sources).index(r["id"]))
    write_json(OUT / "status.json", {"stand": f"{stand:%Y-%m-%dT%H:%M}", "anfragen": f.requests,
                                     "wetter_fehler": wetter_err, "quellen": status_rows})

    n_changed = sum(1 for r in results if r.get("geaendert"))
    n_err = sum(1 for r in results if r["status"] in ("fehler", "blocked", "teilweise"))
    msg = f"Abruf {today.isoformat()}: {n_changed} geändert, {n_err} Fehler"
    if lauf:
        msg = f"Nachgeholt {today.isoformat()}: {len(geholt)} von {len(neu)} Quellen, noch {n_err} Fehler"
    print(msg, f"| heute.md {len(heute.encode('utf-8'))} Bytes | {f.requests} Anfragen")
    if args.commit_msg_file:
        Path(args.commit_msg_file).write_text(msg + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
