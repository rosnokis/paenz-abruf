import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from scraper import details


class KandidatenAusDetailseiten(unittest.TestCase):
    def test_veranstalter_link_auf_detailseite(self):
        out = Path(tempfile.mkdtemp())
        (out / "quellen").mkdir()
        (out / "details").mkdir()
        (out / "quellen" / "liste.md").write_text("★ [Kindertheater](https://liste.example.org/e/1)\n", encoding="utf-8")
        (out / "details" / "a.md").write_text(
            "URL: https://liste.example.org/e/1\nABGERUFEN: 2026-12-15T20:00\nVON: liste\n\n"
            "★ Puppentheater für Kinder ab 3\n[Original bei puppen.de](https://www.puppen.de/termine)\n"
            "[Foto](https://commons.wikimedia.org/x)\n", encoding="utf-8")
        (out / "details" / "b.md").write_text(
            "URL: https://liste.example.org/e/2\nABGERUFEN: 2026-12-15T20:00\nVON: liste\n\n"
            "Konzert für Erwachsene\n[Original](https://www.erwachsen.de/)\n", encoding="utf-8")
        sources = {"liste": {"url": "https://liste.example.org/", "harvest": True},
                   "bekannt": {"url": "https://bekannt.de/"}}
        r = details.run_kandidaten(sources, out, datetime(2026, 12, 15, 20, 0))
        self.assertEqual(r["kandidaten"], 1)
        md = (out / "kandidaten.md").read_text(encoding="utf-8")
        self.assertIn("puppen.de", md)
        self.assertNotIn("wikimedia", md)
        self.assertNotIn("erwachsen.de", md)
        self.assertIn("puppen.de", json.loads((out / "kandidaten-gesehen.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
