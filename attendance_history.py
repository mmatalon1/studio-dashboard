"""Keeps the classes of finished months, so they aren't downloaded from Arbox again on every run.

Arbox limits how many API requests the studio may make, and past months don't change. One row per class
held: date, start time, class type, participants, capacity, Zoom or not. No client or coach details.
The file is still encrypted (with the Arbox API key): on GitHub it sits in the Actions cache of a public
repository. If it's missing or can't be opened, the months are simply downloaded again.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from cryptography.exceptions import InvalidTag

from protect import decrypt, encrypt

HISTORY_PATH = Path("output/attendance_history.enc")
VERSION = 1  # raise when the way classes are counted changes, so saved months are rebuilt


def finished_months(first: date, today: date) -> list[str]:
    """'2026-01', '2026-02', ... up to last month."""
    months, cur = [], first.replace(day=1)
    while cur < today.replace(day=1):
        months.append(f"{cur:%Y-%m}")
        cur = (cur + timedelta(days=32)).replace(day=1)
    return months


def load(secret: str, path: Path = HISTORY_PATH) -> dict[str, list[dict]]:
    """Saved classes by month. Empty if there's no usable file."""
    try:
        data = json.loads(decrypt(json.loads(path.read_text(encoding="utf-8")), secret))
        if data["version"] != VERSION:
            return {}
        return {
            month: [{"date": date.fromisoformat(d), "start": start, "name": name, "count": count, "cap": cap,
                     "coach": "", "zoom": zoom} for d, start, name, count, cap, zoom in rows]
            for month, rows in data["months"].items()
        }
    except (OSError, ValueError, KeyError, TypeError, InvalidTag):
        return {}


def save(months: dict[str, list[dict]], secret: str, path: Path = HISTORY_PATH) -> None:
    data = {"version": VERSION, "months": {
        month: [[c["date"].isoformat(), c["start"], c["name"], c["count"], c["cap"], c["zoom"]] for c in rows]
        for month, rows in months.items()
    }}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(encrypt(json.dumps(data, ensure_ascii=False), secret)), encoding="utf-8")
