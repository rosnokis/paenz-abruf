"""Tests für scraper.orte (ohne Netz)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scraper import orte


class OrteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.patches = [mock.patch.object(orte, "ORTE", t / "orte.yml"),
                        mock.patch.object(orte, "OUT", t / "orte.json")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_anfragen(self):
        q = orte.anfragen("KKT Kölner Künstler:innen Theater, Grüner Weg 5, Ehrenfeld", "Ehrenfeld")
        self.assertEqual(q[0], "Grüner Weg 5, Köln")
        self.assertIn("KKT Kölner Künstler:innen Theater, Köln", q)
        q = orte.anfragen("Interim der Zentralbibliothek, Hohe Str. 68–82, Innenstadt", "Innenstadt")
        self.assertEqual(q[0], "Hohe Straße 68, Innenstadt, Köln")
        q = orte.anfragen("Turnhalle GGS Nesselrodestraße 15, Niehl", "Niehl")
        self.assertIn("Nesselrodestraße 15, Niehl, Köln", q)
        q = orte.anfragen("Hültzstraße/Ecke Aachener Straße, Braunsfeld", "Braunsfeld")
        self.assertEqual(q[0], "Hültzstraße, Braunsfeld, Köln")
        q = orte.anfragen("Erlebnisbauernhof Gertrudenhof, Lortzingstr. 160, Hürth-Hermülheim", "Hürth")
        self.assertEqual(q[0], "Lortzingstr. 160, Hürth")
        q = orte.anfragen("Museum Ludwig, Heinrich-Böll-Platz, Innenstadt", "Innenstadt")
        self.assertEqual(q[0], "Heinrich-Böll-Platz, Innenstadt, Köln")
        self.assertIn("Museum Ludwig, Köln", q)

    def test_plausibel(self):
        m = orte.veedel_mitten()
        self.assertTrue(orte.plausibel(50.9505, 6.9155, "Ehrenfeld", m))
        self.assertFalse(orte.plausibel(50.735, 7.10, "Ehrenfeld", m))
        self.assertTrue(orte.plausibel(50.74, 7.09, "Bonn", m))

    def test_place_ok(self):
        self.assertTrue(orte.place_ok("Bürgerhaus Kalk, Kalk-Mülheimer Str. 58, Kalk"))
        self.assertFalse(orte.place_ok("Infos unter www.example.de"))
        self.assertFalse(orte.place_ok("x" * 200))
        self.assertFalse(orte.place_ok("Strecke siehe Link, Sürth"))

    def test_sammeln_und_out(self):
        data = {"events": [
            {"place": "Bürgerhaus Kalk, Kalk-Mülheimer Str. 58, Kalk", "veedel": "Kalk"},
            {"place": "Bürgerhaus Kalk, Kalk-Mülheimer Str. 58, Kalk", "veedel": "Kalk"},
            {"place": "Alte Feuerwache, Melchiorstr. 3, Agnesviertel", "veedel": "Agnesviertel",
             "lat": 50.95, "lon": 6.95},
        ]}
        f = Path(self.tmp.name) / "data.json"
        f.write_text(json.dumps(data), encoding="utf-8")
        orte.sammeln(str(f))
        liste = orte.lade()
        self.assertEqual([o["place"] for o in liste], ["Bürgerhaus Kalk, Kalk-Mülheimer Str. 58, Kalk"])
        liste[0].update({"lat": 50.9381, "lon": 7.0062, "quelle": "osm"})
        orte.speichere(liste)
        self.assertEqual(orte.pruefe(), 0)
        out = json.loads(orte.OUT.read_text(encoding="utf-8"))
        self.assertEqual(out["orte"], {"Bürgerhaus Kalk, Kalk-Mülheimer Str. 58, Kalk": [50.9381, 7.0062]})

    def test_sammeln_alle(self):
        data = {"events": [{"place": "Alte Feuerwache, Melchiorstr. 3, Agnesviertel", "veedel": "Agnesviertel",
                            "lat": 50.95, "lon": 6.95}]}
        f = Path(self.tmp.name) / "data.json"
        f.write_text(json.dumps(data), encoding="utf-8")
        orte.sammeln(str(f))
        self.assertEqual(orte.lade(), [])
        orte.sammeln(str(f), alle=True)
        self.assertEqual([o["place"] for o in orte.lade()], ["Alte Feuerwache, Melchiorstr. 3, Agnesviertel"])

    def test_vereinfache(self):
        pts = [(50.0, 7.0), (50.00001, 7.001), (50.0, 7.002), (50.01, 7.003)]
        self.assertEqual(orte.vereinfache(pts, 0.0001), [(50.0, 7.0), (50.0, 7.002), (50.01, 7.003)])


if __name__ == "__main__":
    unittest.main()
