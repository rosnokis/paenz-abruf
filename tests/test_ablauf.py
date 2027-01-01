"""Tests with a fake fetcher. They run in a temporary folder and never touch config/ or out/ of
the repository, and never open a network connection.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import argparse
import json
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from scraper import details, extract, main, pflege
from scraper.fetch import Response

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Europe/Berlin")
# Invented addresses on a real-looking domain: the scraper refuses reserved test domains on purpose.
LISTE = "https://buehne-attrappe.koeln/programm"
DETAIL = "https://buehne-attrappe.koeln/stueck/der-kleine-rabe"
TICKET = "https://buehne-attrappe.koeln/tickets/rabe"
SHOP = "https://kasse-attrappe.koeln/rabe"
KAPUTT = "https://kaputt-attrappe.koeln/"


def html(*lines: str) -> bytes:
    return ("<html><body><main>" + "".join(f"<p>{l}</p>" for l in lines) + "</main></body></html>").encode()


class FakeFetcher:
    def __init__(self, pages: dict[str, bytes]):
        self.pages, self.requests, self.asked = pages, 0, []

    def get(self, url, want="html"):
        self.requests += 1
        self.asked.append(url)
        if url in self.pages:
            return Response(url=url, final_url=url, status=200, content=self.pages[url], ctype="text/html")
        return Response(url=url, final_url=url, status=500, error="HTTP 500")

    render = get

    def get_api(self, url):
        return Response(url=url, final_url=url, error="kein Netz im Test")

    def close(self):
        pass


def args(root: Path) -> argparse.Namespace:
    return argparse.Namespace(nur=None, commit_msg_file=None, ohne_wetter=True, ohne_extras=False, root=str(root))


class Ablauf(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        self.write_config(
            [{"id": "buehne", "name": "Bühne", "url": LISTE}, {"id": "kaputt", "name": "Kaputt", "url": KAPUTT}],
            [{"url": TICKET, "bis": "2099-01-01"},
             {"url": "https://buehne-attrappe.koeln/alt", "bis": "2020-01-01"},
             {"url": "https://shop.example/voll"}])
        self.day = datetime(2026, 11, 10, 4, 30, tzinfo=TZ)

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, quellen, tickets):
        (self.root / "config" / "quellen.yml").write_text(yaml.safe_dump({"quellen": quellen}, allow_unicode=True))
        (self.root / "config" / "tickets.yml").write_text(yaml.safe_dump({"seiten": tickets}, allow_unicode=True))

    def run_day(self, pages, offset=0):
        f = FakeFetcher({"https://buehne-attrappe.koeln/robots.txt": b"", **pages})
        main.run(args(self.root), f, self.day + timedelta(days=offset))
        return f, (self.root / "out" / "heute.md").read_text()

    def test_neue_zeile_detailseite_und_rauschen(self):
        base = {LISTE: html("Kindertheater ab 3 Jahren", "1810 Veranstaltungen gefunden", "X/Twitter"),
                TICKET: html("Der kleine Rabe", "Tickets kaufen")}
        _, heute = self.run_day(base)
        self.assertIn("Erstabruf", heute)
        pages = dict(base)
        pages[LISTE] = html("Kindertheater ab 3 Jahren", "1811 Veranstaltungen gefunden", "X/Twitter",
                            f'<a href="{DETAIL}">Der kleine Rabe, Sonntag 15 Uhr</a>')
        pages[DETAIL] = html("Der kleine Rabe", "Sonntag 15.11.2026, 15 Uhr", "Eintritt 6 Euro")
        f, heute = self.run_day(pages, 1)
        self.assertIn("Der kleine Rabe, Sonntag 15 Uhr", heute)
        self.assertNotIn("Veranstaltungen gefunden", heute)
        self.assertNotIn("X/Twitter", heute)
        index = json.loads((self.root / "out" / "details" / "index.json").read_text())
        self.assertIn(DETAIL, index)
        self.assertIn("Eintritt 6 Euro", (self.root / index[DETAIL]["datei"]).read_text())
        self.assertFalse([u for u in f.asked if "example" in u], "Platzhalter-Adresse wurde abgerufen")

    def test_ticketstatus_folgeschritt_ablauf_platzhalter(self):
        pages = {LISTE: html("Programm"), TICKET: html("Der kleine Rabe", f'<a href="{SHOP}">Zum Vorverkauf</a>'),
                 SHOP: html("Der kleine Rabe", "Leider ausverkauft")}
        f, heute = self.run_day(pages)
        seiten = json.loads((self.root / "out" / "tickets.json").read_text())["seiten"]
        self.assertEqual(seiten[TICKET]["s"], "ausverkauft")
        self.assertEqual(seiten[TICKET]["ueber"], SHOP)
        self.assertEqual(seiten[TICKET]["art"], "ticketliste")
        self.assertEqual(list(seiten), [TICKET])
        self.assertNotIn("https://buehne-attrappe.koeln/alt", f.asked)
        self.assertIn("Abgelaufene Ticketseiten", heute)

    def test_teilweise(self):
        self.assertEqual(details.ticket_status(["Sa 14 Uhr ausverkauft", "So 11 Uhr Tickets kaufen"])[0], "teilweise")
        self.assertEqual(details.ticket_status(["Nur noch 3 Karten"])[0], "knapp")
        self.assertEqual(details.ticket_status(["Ein schönes Stück"])[0], "unklar")

    def test_dauerfehler_ab_dem_dritten_tag(self):
        pages = {LISTE: html("Programm"), TICKET: html("Tickets kaufen")}
        for offset in range(3):
            _, heute = self.run_day(pages, offset)
        self.assertIn("## Dauerfehler", heute)
        self.assertRegex(heute, r"`kaputt`: 3 Tage, seit 2026-11-10 – NEU")
        pages["https://kaputt-attrappe.koeln/robots.txt"] = b""
        pages[KAPUTT] = html("Wieder da")
        _, heute = self.run_day(pages, 3)
        self.assertNotIn("## Dauerfehler", heute)


    def test_folge_link_neueste_ausgabe(self):
        start = "https://blog-attrappe.koeln/"
        neu, alt = start + "raetselweg-und-druckwerkstatt/", start + "eislaufen-und-goldwaschen/"
        self.write_config([{"id": "blog", "name": "Blog", "url": LISTE, "urls": [
            {"url": start, "folge_link": {"muster": r"^https://blog-attrappe\.koeln/[a-z0-9-]+/$",
                                          "text": r"20\d\d$", "max": 1}}]}], [])
        pages = {LISTE: html("Programm"), start + "robots.txt": b"",
                 start: html(f'<a href="{start}anmelden/">Kostenlos anmelden</a>',
                             f'<a href="{neu}">Rätselweg und Druckwerkstatt 03 Dez. 2026</a>',
                             f'<a href="{alt}">Eislaufen und Goldwaschen 26 Nov. 2026</a>'),
                 neu: html("Sa 14 bis 17 Uhr: Selbst drucken im Museum")}
        f, _ = self.run_day(pages)
        self.assertIn(neu, f.asked)
        self.assertNotIn(alt, f.asked)
        self.assertNotIn(start + "anmelden/", f.asked)
        md = (self.root / "out" / "quellen" / "blog.md").read_text()
        self.assertIn("## Quelle: " + neu, md)
        self.assertIn("Selbst drucken im Museum", md)

    def test_termine_aus_links(self):
        u = "https://liste-attrappe.koeln/events/"
        def a(slug, text): return f'<a href="{u}{slug}">{text}</a>'
        zeilen = [a("figarino-koeln-2026-12-12", "Figarinos Laden Theater 12. Dez. 16:00 Uhr Comedia · Köln"),
                  a("fest-koeln-2026-12-13", "Kinderfest Fest 13. Dez. 14:00–16:30 Uhr Aula Nord · Köln · 9 km"),
                  a("zoo-koeln-2026-11-20", "Lichter im Zoo Tiererlebnis 3. Jan. 17:30 Uhr Zoo · Köln"),
                  a("fern-bonn-2026-12-14", "Zu weit weg Theater 14. Dez. 15:00 Uhr Oper · Bonn · 25 km"),
                  a("gross-koeln-2026-12-15", "Erst später Workshop ab 8 Jahren Workshop 15. Dez. 15:00 Uhr Museum · Köln"),
                  a("dauer-koeln-2026-11-01", "Ausstellung Theater Läuft bis 3. Jan. 2027 Zelt · Köln"),
                  a("alt-koeln-2026-11-02", "Schon vorbei Theater 2. Nov. 15:00 Uhr Saal · Köln"),
                  a("spaet-koeln-2027-04-02", "Noch lange hin Theater 2. Apr. 15:00 Uhr Saal · Köln")]
        lines = extract.html_to_lines(html(*zeilen), "https://liste-attrappe.koeln/")[0]
        ev = extract.events_from_links(lines, date(2026, 12, 1), 15, 42, r"\bab 8\b")
        self.assertEqual([(e["name"], e["startDate"]) for e in ev],
                         [("Figarinos Laden", "2026-12-12T16:00"), ("Kinderfest (Aula Nord)", "2026-12-13T14:00"),
                          ("Lichter im Zoo", "2027-01-03T17:30")])
        self.assertEqual(ev[1]["location"], {"name": "Aula Nord", "address": "Köln"})
        self.assertEqual(ev[1]["url"], u + "fest-koeln-2026-12%2D13")

    def test_folge_link_ohne_textmuster_ignoriert_menue(self):
        start = "https://blog-attrappe.koeln/"
        neu, alt = start + "raetselweg-und-druckwerkstatt/", start + "eislaufen-und-goldwaschen/"
        self.write_config([{"id": "blog", "name": "Blog", "url": start,
                            "folge_link": {"muster": r"^https://blog-attrappe\.koeln/[a-z0-9-]+/$", "max": 1}}], [])
        seite = (f'<html><body><nav><a href="{start}anmelden/">Anmelden</a></nav><main>'
                 f'<article><h2><a href="{neu}">Rätselweg und Druckwerkstatt</a></h2><p>3. Dez. 2026</p></article>'
                 f'<article><h2><a href="{alt}">Eislaufen und Goldwaschen</a></h2><p>26. Nov. 2026</p></article>'
                 f'<p><a href="{start}page/2/">Alle anzeigen</a></p></main></body></html>').encode()
        pages = {start + "robots.txt": b"", start: seite, neu: html("Sa 14 bis 17 Uhr: Selbst drucken")}
        f, _ = self.run_day(pages)
        self.assertEqual([u for u in f.asked if u.startswith(start) and u not in (start, start + "robots.txt")], [neu])


class Pflege(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "quellen.yml").write_text(
            "# Kommentar bleibt\nquellen:\n- id: buehne\n  name: Bühne\n  url: https://buehne-attrappe.koeln/\n")
        (self.root / "config" / "tickets.yml").write_text(
            "seiten:\n- url: https://buehne-attrappe.koeln/alt\n  bis: 2020-01-01\n")
        self.bis = (pflege.today() + timedelta(days=20)).isoformat()

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, *argv):
        return pflege.main(["--root", str(self.root), *argv])

    def test_ticket(self):
        self.assertEqual(self.call("ticket", TICKET, "--note", "Rabe, So 15.11.", "--bis", self.bis), 0)
        self.assertEqual(self.call("ticket", "https://shop.example/x", "--note", "x", "--bis", self.bis), 1)
        self.assertEqual(self.call("ticket", "http://buehne-attrappe.koeln/x", "--note", "x", "--bis", self.bis), 1)
        self.assertEqual(self.call("ticket", TICKET + "2", "--note", "Mail an a@b.de", "--bis", self.bis), 1)
        self.assertEqual(self.call("ticket", TICKET + "3", "--note", "ok", "--bis", "2020-01-01"), 1)
        self.assertEqual(self.call("aufraeumen"), 0)
        self.assertEqual([t["url"] for t in pflege.load_tickets(self.root)], [TICKET])
        self.assertEqual(self.call("pruefe"), 0)

    def test_vorschlaege_ohne_shell(self):
        # Text aus vorschlaege.json erreicht nie eine Shell: das Werkzeug liest die Datei selbst.
        heute = pflege.today().isoformat()
        datei = self.root / "vorschlaege.json"
        datei.write_text(json.dumps({"stand": heute, "tickets": [
            {"url": TICKET, "note": "Rabe, 15.11.", "bis": self.bis, "am": heute},
            {"url": TICKET + "/b", "note": 'x"; $(touch /tmp/boese) "', "bis": self.bis, "am": heute},
            {"url": "https://buehne-attrappe.koeln/$(id)", "note": "ok", "bis": self.bis, "am": heute},
            {"url": TICKET + "/alt", "note": "alt", "bis": self.bis, "am": "2020-01-01"}],
            "quellen": [{"url": "https://neu-attrappe.koeln/termine", "name": "Neues Theater", "gruppe": "Erfunden",
                         "note": "Kindertheater", "am": heute}]}), encoding="utf-8")
        self.assertEqual(self.call("vorschlaege", str(datei), "--liste"), 0)
        self.assertEqual(self.call("vorschlaege", str(datei), "--ohne", "q1"), 0)
        self.assertEqual([t["url"] for t in pflege.load_tickets(self.root)], ["https://buehne-attrappe.koeln/alt", TICKET])
        self.assertEqual(self.call("vorschlaege", str(datei)), 0)
        neu = pflege.load_sources(self.root)[-1]
        self.assertEqual((neu["id"], neu["group"]), ("neues-theater", "Übersichten"))
        datei.write_text("kein json", encoding="utf-8")
        self.assertEqual(self.call("vorschlaege", str(datei)), 1)

    def test_tageslimit(self):
        for i in range(pflege.MAX_TICKETS_TAG):
            self.assertEqual(self.call("ticket", f"{TICKET}/{i}", "--note", "n", "--bis", self.bis), 0)
        self.assertEqual(self.call("ticket", f"{TICKET}/zuviel", "--note", "n", "--bis", self.bis), 1)

    def test_quelle(self):
        self.assertEqual(self.call("quelle", "--name", "Neues Kindertheater Köln", "--url",
                                   "https://neues-theater-attrappe.koeln/spielplan", "--harvest"), 0)
        self.assertEqual(self.call("quelle", "--name", "Doppelt", "--url", "https://buehne-attrappe.koeln/x"), 0)
        text = (self.root / "config" / "quellen.yml").read_text()
        self.assertIn("# Kommentar bleibt", text)
        self.assertEqual([s["id"] for s in pflege.load_sources(self.root)], ["buehne", "neues-kindertheater-koeln"])
        self.assertEqual(self.call("pruefe"), 0)


class Repo(unittest.TestCase):
    """The real repository must be free of test leftovers."""

    def test_konfiguration_gueltig(self):
        self.assertEqual(pflege.main(["pruefe"]), 0)

    def test_keine_platzhalter_in_out(self):
        pat = re.compile(r"https?://[A-Za-z0-9.-]*(\.example\b|example\.(com|org|net)|attrappe\.koeln|localhost)")
        hits = [str(p.relative_to(ROOT)) for p in (ROOT / "out").rglob("*")
                if p.is_file() and p.suffix in (".md", ".json") and pat.search(p.read_text(encoding="utf-8"))]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
