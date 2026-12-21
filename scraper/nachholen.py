"""Decides whether a later run of the same night should retry the sources that failed.

Only the standard library is used, so the workflow can ask before installing any package:

  python -m scraper.nachholen      # prints "ja" or "nein"

The first run of a night writes out/lauf.json (its full result). A later run fetches only the failed
sources again, on another runner, and rebuilds out/heute.md from both (main.py --nachholen).
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Europe/Berlin")
MAX_VERSUCHE = 2
AB, BIS = (18, 0), (5, 45)  # the morning run reads the result at 06:16, never change it after that
# Worth a second attempt. Not: HTTP 403/404, robots.txt rules, parser errors.
VORUEBERGEHEND = re.compile(r"Netzwerkfehler|Timeout|HTTP 5\d\d|robots\.txt nicht erreichbar|Browserfehler")


def abruftag(t: datetime) -> date:
    """A fetch from 18:00 on already counts for the next day."""
    return (t.replace(tzinfo=None) + timedelta(hours=6)).date()


def fehlende(lauf: dict) -> list[str]:
    return [r["id"] for r in lauf.get("results", [])
            if r.get("status") in ("fehler", "teilweise") and not r.get("selten_versuch") and VORUEBERGEHEND.search(r.get("fehler") or "")]


def noetig(lauf: dict, jetzt: datetime) -> bool:
    try:
        stand = datetime.fromisoformat(lauf["stand"])
    except (KeyError, TypeError, ValueError):
        return False
    uhr = (jetzt.hour, jetzt.minute)
    return (abruftag(stand) == abruftag(jetzt) and (uhr >= AB or uhr < BIS)
            and lauf.get("versuche", 0) < MAX_VERSUCHE and bool(fehlende(lauf)))


def main() -> None:
    try:
        lauf = json.loads((ROOT / "out" / "lauf.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        lauf = {}
    print("ja" if noetig(lauf, datetime.now(TZ)) else "nein")


if __name__ == "__main__":
    main()
