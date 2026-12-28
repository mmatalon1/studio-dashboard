"""Creates follow-up tasks in Arbox for the studio manager.

Three kinds of task, all assigned to Shiran:
  renewal  An active membership is about to end: 14 days before its end date (5 days for one-month
           memberships), or a punch card with 2 entries or fewer left. Skipped if the client already
           has a later membership.
  lead     An open lead entered in the last few days: a call the morning after it was created.
  trial    A trial package ended (expired or used up) in the past week and the client bought nothing.

Each task's description ends with a reference tag, e.g. [ref:renewal:123456]. Existing tasks (open or
done) are checked for that tag first, so running this again never creates a task twice.
Tasks should be marked done in Arbox, not deleted: a deleted task can be created again while its
condition still holds.

Dry run by default: prints what it would create and changes nothing. --apply creates the tasks.
--quiet prints counts only (the GitHub repository and its logs are public, so no client names there).

Usage:  python create_tasks.py [--apply] [--quiet]
"""
from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from arbox_client import ArboxClient

ASSIGNEE_ID = 233415          # שירן מטלון (staff user id in Arbox)
TASK_TYPE_RENEWAL = "חידוש מנוי"
TASK_TYPE_RETENTION = "שימור לקוחות"
REMINDER_TIME = time(9, 0)

RENEWAL_DAYS_BEFORE = 14
RENEWAL_DAYS_BEFORE_SHORT = 5   # memberships of one month or less
LOW_SESSIONS = 2                # punch card: this many entries left or fewer
LOW_SESSIONS_MAX_DAYS_AHEAD = 90  # ...but only for cards ending within this many days
LEAD_LOOKBACK_DAYS = 3          # only leads entered recently (no flood of old leads)
TRIAL_LOOKBACK_DAYS = 7         # only trials that ended recently
EXISTING_TASKS_LOOKBACK_DAYS = 120

REF_RE = re.compile(r"\[ref:(\w+):(\d+)\]")


@dataclass
class PlannedTask:
    kind: str               # renewal / lead / trial
    ref_id: int             # membership_user_id (renewal, trial) or user_id (lead)
    user_id: int
    name: str
    reminder: datetime
    task_type: str
    text: str

    @property
    def ref(self) -> str:
        return f"[ref:{self.kind}:{self.ref_id}]"

    @property
    def description(self) -> str:
        return f"{self.text} {self.ref}"


def to_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


def at_reminder(day: date, today: date) -> datetime:
    return datetime.combine(max(day, today), REMINDER_TIME)


def is_trial(m: dict, types: dict) -> bool:
    name = m.get("membership_type_name") or ""
    return (types.get(m["membership_type_id"]) or {}).get("type") == "trial" or "נסיון" in name or "ניסיון" in name


def plan_renewals(memberships: list[dict], types: dict, today: date) -> list[PlannedTask]:
    live = [m for m in memberships if str(m.get("cancelled")) == "0" and not is_trial(m, types)]
    by_user: dict[int, list[dict]] = {}
    for m in live:
        by_user.setdefault(m["user_id"], []).append(m)

    tasks = []
    for m in live:
        end = to_date(m.get("end_date"))
        if str(m.get("active")) != "1" or not end or end < today:
            continue  # FreeFit passes and other undated memberships have no end to renew
        mtype = types.get(m["membership_type_id"]) or {}
        one_month = mtype.get("period_time_unit") == "Month" and (mtype.get("period_amount") or 99) <= 1
        days_before = RENEWAL_DAYS_BEFORE_SHORT if one_month else RENEWAL_DAYS_BEFORE
        left = m.get("sessions_left")
        low = (m.get("type") == "session" and left is not None and left <= LOW_SESSIONS
               and end <= today + timedelta(days=LOW_SESSIONS_MAX_DAYS_AHEAD))
        ending = end <= today + timedelta(days=days_before)
        if not (ending or low):
            continue
        start = to_date(m.get("start_date")) or today
        renewed = any(
            o is not m and (to_date(o.get("end_date")) or date.min) > end and (to_date(o.get("start_date")) or date.max) >= start
            for o in by_user[m["user_id"]]
        )
        if renewed:
            continue
        reason = f"מסתיים ב־{end:%d.%m}"
        if m.get("type") == "session" and left is not None:
            reason += ", נשארה כניסה אחת" if left == 1 else f", נשארו {left} כניסות"
        trigger = today if low and not ending else end - timedelta(days=days_before)
        tasks.append(PlannedTask(
            kind="renewal", ref_id=m["membership_user_id"], user_id=m["user_id"],
            name=" ".join((m.get("full_name") or "").split()), reminder=at_reminder(trigger, today),
            task_type=TASK_TYPE_RENEWAL,
            text=f"חידוש מנוי: {' '.join((m.get('membership_type_name') or '').split())} {reason}",
        ))
    return tasks


def plan_leads(leads: list[dict], today: date) -> list[PlannedTask]:
    tasks = []
    for lead in leads:  # the leads endpoint returns open (in-process) leads only
        created = to_date(lead.get("created_time"))
        if not created or created < today - timedelta(days=LEAD_LOOKBACK_DAYS):
            continue
        source = f" (מקור: {lead['lead_source']})" if lead.get("lead_source") else ""
        tasks.append(PlannedTask(
            kind="lead", ref_id=lead["user_id"], user_id=lead["user_id"],
            name=" ".join(f"{lead.get('first_name') or ''} {lead.get('last_name') or ''}".split()),
            reminder=at_reminder(created + timedelta(days=1), today),
            task_type=TASK_TYPE_RETENTION,
            text=f"שיחה עם ליד: נכנס ב־{created:%d.%m}{source}",
        ))
    return tasks


def plan_trials(memberships: list[dict], types: dict, today: date) -> list[PlannedTask]:
    live = [m for m in memberships if str(m.get("cancelled")) == "0"]
    by_user: dict[int, list[dict]] = {}
    for m in live:
        by_user.setdefault(m["user_id"], []).append(m)

    since = today - timedelta(days=TRIAL_LOOKBACK_DAYS)
    tasks = []
    for m in live:
        if not is_trial(m, types):
            continue
        end = to_date(m.get("end_date"))
        used_up_on = to_date(m.get("updated_at")) if m.get("sessions_left") == 0 else None
        ended = (end if end and since <= end < today else None) or (used_up_on if used_up_on and used_up_on >= since else None)
        if not ended:
            continue
        trial_start = to_date(m.get("start_date")) or to_date(m.get("created_at")) or date.min
        bought = any(
            not is_trial(o, types) and (to_date(o.get("created_at")) or date.min) >= trial_start
            for o in by_user[m["user_id"]]
        )
        if bought:
            continue
        tasks.append(PlannedTask(
            kind="trial", ref_id=m["membership_user_id"], user_id=m["user_id"],
            name=" ".join((m.get("full_name") or "").split()),
            reminder=at_reminder(ended + timedelta(days=1), today),
            task_type=TASK_TYPE_RETENTION,
            text=f"סיום שיעורי ניסיון בלי רכישה: {' '.join((m.get('membership_type_name') or '').split())}, הסתיים ב־{ended:%d.%m}",
        ))
    return tasks


def task_refs(tasks: list[dict]) -> set[str]:
    return {f"[ref:{kind}:{ref_id}]" for t in tasks for kind, ref_id in REF_RE.findall(t.get("description") or "")}


def run(arbox: ArboxClient, today: date, memberships: list[dict], types: dict, *, apply: bool, quiet: bool) -> list[dict]:
    """Plans the tasks and, with apply, creates the missing ones. Returns Arbox's tasks, including the new ones."""
    planned = (plan_renewals(memberships, types, today) + plan_leads(arbox.leads(), today)
               + plan_trials(memberships, types, today))
    tasks = arbox.tasks(today - timedelta(days=EXISTING_TASKS_LOOKBACK_DAYS), today + timedelta(days=30))
    done = task_refs(tasks)
    new = [t for t in planned if t.ref not in done]

    counts = {k: sum(1 for t in new if t.kind == k) for k in ("renewal", "lead", "trial")}
    mode = "Creating" if apply else "Dry run, would create"
    print(f"{mode} {len(new)} task(s) {counts}; {len(planned) - len(new)} already exist.")
    new.sort(key=lambda t: (t.reminder, t.kind))
    if not quiet:
        for t in new:
            print(f"  {t.reminder:%d.%m %H:%M}  {t.task_type:12}  {t.name:24}  {t.text}")
    if not (apply and new):
        return tasks

    type_ids = {t["type"]: t["task_type_id"] for t in arbox.task_types()}
    missing = {t.task_type for t in new} - type_ids.keys()
    if missing:
        raise SystemExit(f"Task type(s) not found in Arbox: {', '.join(missing)}")
    location_id = arbox.locations()[0]["location_id"]
    for t in new:
        arbox.create_task(location_id=location_id, task_type_id=type_ids[t.task_type], reminder=t.reminder,
                          user_id=t.user_id, assigned_to=ASSIGNEE_ID, description=t.description)

    # Read back only the days the new tasks fall on (today or tomorrow, so one request).
    fresh = arbox.tasks(min(t.reminder for t in new).date(), max(t.reminder for t in new).date())
    return list({t["task_id"]: t for t in tasks + fresh}.values())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="create the tasks in Arbox (default: dry run)")
    parser.add_argument("--quiet", action="store_true", help="print counts only, no client names")
    args = parser.parse_args()

    arbox = ArboxClient()
    types = {t["membership_type_id"]: t for t in arbox.membership_types()}
    run(arbox, date.today(), arbox.user_memberships(), types, apply=args.apply, quiet=args.quiet)


if __name__ == "__main__":
    main()
