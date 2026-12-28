"""The scheduled run: creates follow-up tasks in Arbox, then builds output/dashboard.html.

Both steps share one download of memberships and tasks, because Arbox limits the number of API requests.
Prints counts only: the GitHub repository and its logs are public, so no client names may reach them.

Usage:  python refresh.py [--apply]     (without --apply no tasks are created)
"""
from __future__ import annotations

import argparse
import sys
from datetime import date

import create_tasks
import generate_dashboard
from arbox_client import ArboxClient, ArboxError


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="create the tasks in Arbox (default: dry run)")
    args = parser.parse_args()

    today = date.today()
    arbox = ArboxClient()
    try:
        types = {t["membership_type_id"]: t for t in arbox.membership_types()}
        memberships = arbox.user_memberships()
        tasks = create_tasks.run(arbox, today, memberships, types, apply=args.apply, quiet=True)
        generate_dashboard.build(arbox, today, memberships, types, tasks)
    except ArboxError as err:
        print(f"::error::Arbox: {err}")  # shown at the top of the run's page on GitHub
        sys.exit(1)
    finally:
        print(f"Arbox requests in this run: {arbox.requests_made}")


if __name__ == "__main__":
    main()
