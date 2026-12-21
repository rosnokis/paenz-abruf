"""Zweiter Versuch in derselben Nacht, Platzverteilung in heute.md und Schutz vor defekten Daten (ohne Netz)."""
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import yaml

from scraper import details, extract, kurse, main, nachholen, orte
from scraper.fetch import Fetcher, Response

from tests.test_ablauf import DETAIL, KAPUTT, LISTE, TICKET, FakeFetcher, args, html

TZ = nachholen.TZ


class Ausfall(FakeFetcher):
    """Nicht hinterlegte Seiten sind wie bei einer Netzstörung nicht erreichbar."""

    def get(self, url, want="html"):
        r = super().get(url, want)
        if r.error:
            r.status, r.error = None, "Netzwerkfehler: ConnectionError"
        return r


class Nachholen(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        self.quellen([{"id": "buehne", "name": "Bühne", "url": LISTE}, {"id": "kaputt", "name": "Kaputt", "url": KAPUTT}])
        (self.root / "config" / "tickets.yml").write_text(yaml.safe_dump({"seiten": [{"url": TICKET, "bis": "2099-01-01"}]}))

    def tearDown(self):
        self.tmp.cleanup()

    def quellen(self, liste):
        (self.root / "config" / "quellen.yml").write_text(yaml.safe_dump({"quellen": liste}, allow_unicode=True))

    def lauf(self, pages, stand, nachholen_=False):
        f, a = Ausfall(pages), args(self.root)
        a.nachholen = nachholen_
        main.run(a, f, stand)
        return f, (self.root / "out" / "heute.md").read_text(encoding="utf-8")

    def json(self, name):
        return json.loads((self.root / "out" / name).read_text(encoding="utf-8"))

    def test_nur_ausgefallene_quellen(self):
        alles = {LISTE: html("Programm"), KAPUTT: html("Altes Stück"), TICKET: html("Tickets kaufen")}
        self.lauf(alles, datetime(2026, 12, 19, 23, 0, tzinfo=TZ))
        erste = {LISTE: html("Programm", "Kindertheater am Sonntag"), TICKET: html("Tickets kaufen")}
        _, heute = self.lauf(erste, datetime(2026, 12, 20, 23, 0, tzinfo=TZ))
        self.assertIn("`kaputt`: fehler", heute)
        zweite = {KAPUTT: html("Altes Stück", f'Neues Puppentheater <a href="{DETAIL}">Rabe</a>'), DETAIL: html("Rabe, 6 Euro")}
        f, heute = self.lauf(zweite, datetime(2026, 12, 21, 0, 50, tzinfo=TZ), True)
        self.assertEqual(f.asked, [KAPUTT, DETAIL])  # weder die gute Quelle noch die Ticketseite erneut
        self.assertTrue(heute.startswith("STAND: 2026-12-20T23:00\n"))
        self.assertIn("Kindertheater am Sonntag", heute)  # vom ersten Lauf
        self.assertIn("Neues Puppentheater", heute)       # nachgeholt
        self.assertIn("00:50 Uhr: 1 von 1 Quellen (kaputt)", heute)
        self.assertNotIn("`kaputt`: fehler", heute)
        self.assertEqual({q["id"]: q["status"] for q in self.json("status.json")["quellen"]}, {"buehne": "ok", "kaputt": "ok"})
        self.assertFalse(nachholen.noetig(self.json("lauf.json"), datetime(2026, 12, 21, 1, 50, tzinfo=TZ)))

    def test_erneuter_ausfall_zaehlt_nur_einen_tag(self):
        self.lauf({LISTE: html("Programm"), TICKET: html("x y")}, datetime(2026, 12, 20, 23, 0, tzinfo=TZ))
        for stunde in (0, 1, 2):
            f, heute = self.lauf({}, datetime(2026, 12, 21, stunde, 50, tzinfo=TZ), True)
        self.assertEqual(f.asked, [])  # höchstens zwei Versuche
        self.assertIn("`kaputt`: fehler (seit 2026-12-20)", heute)
        zeile = next(q for q in self.json("status.json")["quellen"] if q["id"] == "kaputt")
        self.assertEqual(zeile["fehler_tage"], 1)

    def test_zeitfenster(self):
        lauf = {"stand": "2026-12-20T23:19", "results": [{"id": "a", "status": "fehler", "fehler": "Timeout"}]}
        t = lambda *a: nachholen.noetig(lauf, datetime(2026, 12, *a, tzinfo=TZ))
        self.assertTrue(t(20, 23, 50))
        self.assertTrue(t(21, 5, 40))
        self.assertFalse(t(21, 5, 50))   # der Morgenlauf liest gleich
        self.assertFalse(t(21, 12, 0))
        self.assertFalse(t(21, 18, 30))  # neuer Abruftag: ganzer Abruf
        for fehler in ("HTTP 404", "gesperrt (HTTP 403)", "robots.txt verbietet den Abruf"):
            lauf["results"][0]["fehler"] = fehler
            self.assertFalse(t(20, 23, 50), fehler)

    def test_selten_einmal_pro_woche(self):
        self.quellen([{"id": "buehne", "name": "Bühne", "url": LISTE, "selten": "gesperrt"}])
        versucht = []
        for tag in range(20, 30):  # Abrufe abends; So 20.12. und So 27.12. zählen für den Montag
            f, _ = self.lauf({LISTE: html("Programm")}, datetime(2026, 12, tag, 23, 0, tzinfo=TZ))
            if LISTE in f.asked:
                versucht.append(tag)
        self.assertEqual(versucht, [20, 27])

    def test_ohne_inhalt_wird_gemeldet(self):
        self.quellen([{"id": "pdf", "name": "PDF", "url": LISTE, "typ": "nippes_pdf"}])
        leer = main.Section(LISTE)
        leer.empty = True
        with mock.patch.object(main, "process", return_value=([leer], "keine Ausgabe")):
            for tag in range(1, 15):
                _, heute = self.lauf({}, datetime(2026, 12, tag, 23, 0, tzinfo=TZ))
                self.assertEqual("14 Tage ohne Inhalt, seit 2026-12-01 – NEU" in heute, tag == 14)

    def test_fehler_in_einer_quelle_stoppt_nicht_die_anderen(self):
        echt = main.process

        def process(f, src, *rest):
            if src["id"] == "kaputt":
                raise RuntimeError("boom")
            return echt(f, src, *rest)
        with mock.patch.object(main, "process", side_effect=process):
            _, heute = self.lauf({LISTE: html("Programm")}, datetime(2026, 12, 20, 23, 0, tzinfo=TZ))
        self.assertIn("interner Fehler: RuntimeError", heute)
        self.assertIn("ok: 1", heute)


class Platz(unittest.TestCase):
    def test_kinderzeilen_zuerst(self):
        lang = ["Neue Zeilen (60, davon 20 ★):"] + ["  ★ Kindertheater " + "x" * 80] * 20 + ["  Konzert " + "y" * 80] * 40
        kurz = ["Neue Zeilen (2, davon 1 ★):", "  ★ Basteln", "  Sonstiges"]
        z = main.share_budget({"lang": lang, "kurz": kurz}, 2600)
        self.assertEqual(z["kurz"], {0, 1, 2})
        self.assertTrue(set(range(21)) <= z["lang"])
        self.assertLess(len(z["lang"]), len(lang))


class DefekteDaten(unittest.TestCase):
    def test_freizeitkalender_liste_mit_base(self):
        pdf = "files/2026/Freizeitkalender_{}_2026.pdf"
        seite = '<head><base href="https://sozial.koeln/"></head>' + "".join(
            f'<a href="{pdf.format(d)}">x</a>' for d in ("30_November", "07_Dezember", "02_November", "14_Dezember"))
        self.assertEqual(main.nippes_editions(seite.encode(), "https://sozial.koeln/aktuelles/liste.html", date(2026, 12, 21)),
                         ["https://sozial.koeln/" + pdf.format(d) for d in ("14_Dezember", "07_Dezember")])
        self.assertEqual(main.nippes_editions(seite.encode(), "https://sozial.koeln/", date(2027, 2, 1)), [])

    def test_kaputter_link_verwirft_nur_sich_selbst(self):
        seite = '<main><p>Kindertheater</p><a href="http://[Anmeldung]/x">hier</a> <a href="/ok">weiter</a></main>'
        lines, _, _ = extract.html_to_lines(seite, "https://a.de/")
        self.assertIn("Kindertheater", lines[0])
        self.assertTrue(any("https://a.de/ok" in l for l in lines))
        self.assertEqual(details.links_in(["[a](https://[x/y) [b](https://b.de/)"]), [("b", "https://b.de/", mock.ANY)])

    def test_kaputte_weiterleitung(self):
        f = Fetcher()
        antwort = mock.Mock(status_code=302, headers={"Location": "http://[kaputt/"})
        with mock.patch.object(f, "_address_problem", return_value=None), mock.patch.object(f, "_wait"), \
                mock.patch.object(f.session, "get", return_value=antwort):
            r = f._raw_get_once("https://a.de/", ("text/html",))
        self.assertIn("ungültige Adresse", r.error)

    def test_ticketstatus(self):
        s = lambda *l: details.ticket_status(list(l))[0]
        self.assertEqual(s("[buy ticket Der König December 21](https://shop.oper.koeln/x)"), "verfuegbar")
        self.assertEqual(s("Metropol Theater", "ab 10,00 €", "Tickets"), "verfuegbar")
        self.assertEqual(s("ab 16,00 €", "Ausverkauft"), "ausverkauft")
        self.assertEqual(s("Termine und Tickets", "Tickets"), "unklar")
        self.assertEqual(s("Termin (strukturiert): 2026-12-21 | Zirkus | 12 EUR SoldOut"), "ausverkauft")

    def test_zeichencodes_in_termindaten(self):
        ev = extract.normalize_event({"name": "&#8222;Toni singt&#8220; Baby &amp; Beat", "location": {"name": False},
                                      "url": "https://a.de/e?x=1&copy=2"}, "https://a.de/")
        self.assertEqual(ev["name"], "\u201eToni singt\u201c Baby & Beat")
        self.assertEqual(ev["url"], "https://a.de/e?x=1&copy=2")
        self.assertNotIn("False", str(ev.get("location")))

    def test_kursliste_bricht_nicht_ein(self):
        alt = [{"id": f"ff-{i}", "ende": "2027-02-01"} for i in range(20)] + [{"id": "bw-1", "ende": "2027-02-01"}]
        self.assertEqual(kurse.einbruch(alt, alt[:12], date(2026, 12, 21)), [])
        self.assertEqual(len(kurse.einbruch(alt, alt[:5], date(2026, 12, 21))), 1)
        self.assertEqual(kurse.einbruch(alt, [], date(2027, 3, 1)), [])  # alle regulär vorbei

    def test_ortssuche_netzfehler_ist_kein_fehlversuch(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(orte, "ORTE", Path(t) / "orte.yml"), \
                mock.patch.object(orte, "OUT", Path(t) / "orte.json"), mock.patch("time.sleep"), \
                mock.patch("requests.Session.get", side_effect=OSError("Netz weg")) as get:
            orte.speichere([{"place": "Bürgerhaus Kalk, Kalk", "veedel": "Kalk", "versuche": 0}])
            orte.suche()
            self.assertEqual(orte.lade()[0]["versuche"], 0)
            get.side_effect = None
            get.return_value.json.return_value = []
            orte.suche()
            self.assertEqual(orte.lade()[0]["versuche"], 1)


if __name__ == "__main__":
    unittest.main()
