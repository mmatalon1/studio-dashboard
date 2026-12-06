"""Active members who haven't come to the studio in the last N days (default 7).

Uses Arbox's own absence report (group_by=user): active members with no visit in the window.
Writes output/absent_members.csv (opens in Excel with Hebrew intact) and prints a summary.

Usage:  python absent_members.py [days]
"""
import csv
import sys
from datetime import date, timedelta
from pathlib import Path

from arbox_client import ArboxClient


def absent_members(arbox: ArboxClient, days: int = 7, today: date | None = None) -> list[dict]:
    today = today or date.today()
    start = today - timedelta(days=days)
    rows = arbox.get_all(
        "reports/absenceReport",
        {"fromDate": start.isoformat(), "toDate": today.isoformat(), "group_by": "user"},
    )
    for r in rows:
        last = r.get("last_seen")
        r["days_absent"] = (today - date.fromisoformat(last[:10])).days if last else None
    # Longest absence first; members never seen at the end.
    rows.sort(key=lambda r: (r["days_absent"] is None, -(r["days_absent"] or 0)))
    return rows


def main() -> None:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    rows = absent_members(ArboxClient(), days)

    out = Path("output")
    out.mkdir(exist_ok=True)
    path = out / "absent_members.csv"
    fields = ["full_name", "phone", "last_seen", "days_absent", "membership_name",
              "future_registration", "debt", "assigned_staff"]
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    print(f"{len(rows)} active members haven't come in {days}+ days -> {path}")


if __name__ == "__main__":
    main()
