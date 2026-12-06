"""Connection check: pulls a few datasets from Arbox and prints how many rows came back."""
from datetime import date, timedelta

from arbox_client import ArboxClient


def main() -> None:
    arbox = ArboxClient()
    today = date.today()
    last_week = today - timedelta(days=6)

    checks = {
        "locations": arbox.locations,
        "users (all clients)": arbox.users,
        "leads": arbox.leads,
        "membership types": arbox.membership_types,
        "active members report": lambda: arbox.report("activeMembersReport"),
        "schedule (last 7 days)": lambda: arbox.schedule(last_week, today),
        "bookings (last 7 days)": lambda: arbox.report("bookingsReport", last_week, today),
        "sales (last 7 days)": lambda: arbox.report("salesReport", last_week, today),
    }
    for name, fetch in checks.items():
        print(f"{name:28} {len(fetch()):>6} rows")


if __name__ == "__main__":
    main()
