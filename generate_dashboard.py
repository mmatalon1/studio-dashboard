"""Builds output/dashboard.html: a single self-contained studio dashboard to send to the studio.

Tabs: open tasks (created in Arbox by create_tasks.py), who hasn't come (absence by time buckets),
client birthdays by month, average participants per class by month, and joining / leaving per month.
All data is embedded in the file (no API key, no server). The page is pre-rendered HTML, so it
still shows the data where JavaScript doesn't run (e.g. some phone file previews); tabs, filters,
search and the editable WhatsApp messages work when it's opened in a normal browser.

Usage:  python generate_dashboard.py   (the scheduled run uses refresh.py, which also creates the tasks)
"""
from __future__ import annotations

import html
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import attendance_history
from arbox_client import ArboxClient

ABSENCE_MESSAGE = "היי {שם}, מתגעגעות אלייך בסטודיו 🙂 נשמח לראות אותך בשיעור השבוע!"
BIRTHDAY_MESSAGE = "מזל טוב {שם}! 🎂 מאחלות לך שנה מלאה בבריאות, כוח ושמחה. מחכות לך בסטודיו 💪"

# Tasks tab: WhatsApp message per task kind (kind comes from the [ref:<kind>:<id>] tag create_tasks.py adds)
TASK_MESSAGES = {
    "renewal": ("חידוש מנוי", "היי {שם}, המנוי שלך בסטודיו מסתיים בקרוב 🙂 רוצה שנחדש אותו כדי שלא תפספסי אימונים?"),
    "lead": ("ליד", "היי {שם}, תודה שהתעניינת בסטודיו! 🙂 אשמח לספר לך על השיעורים ולתאם לך שיעור ניסיון."),
    "trial": ("סיום שיעורי ניסיון", "היי {שם}, איך היו שיעורי הניסיון? 🙂 אשמח לעזור לך לבחור מנוי שמתאים לך."),
    "other": ("משימה אחרת", "היי {שם} 🙂"),
}
# Joining & leaving tab: WhatsApp message per group in the names list
JL_MESSAGES = {
    "new": ("הצטרפו (חדשות)", "היי {שם}, איזה כיף שהצטרפת לסטודיו! 🙂 אם יש שאלה על השיעורים או המנוי, אני כאן."),
    "returning": ("חזרו", "היי {שם}, כל כך כיף שחזרת לסטודיו! 💪 מחכות לך בשיעורים."),
    "left": ("עזבו", "היי {שם}, מתגעגעות אלייך בסטודיו 💜 נשמח לשמוע איך את, ואם תרצי לחזור יש לנו הצעה בשבילך."),
}
JOIN_LEAVE_GRACE_DAYS = 14  # a membership renewed within this many days of the last one ending is not a leave
TASKS_LOOKBACK_DAYS = 60  # open tasks whose reminder is up to this many days ago...
TASKS_AHEAD_DAYS = 14      # ...or up to this many days ahead
TASK_REF_RE = re.compile(r"\s*\[ref:(\w+):\d+\]")

# (key, title, min_days, max_days, open_by_default)
BUCKETS = [
    ("never", "רשומות אבל עוד לא הגיעו", None, None, True),
    ("month", "לא הגיעו מעל חודש", 31, 10**6, True),
    ("weeks", "לא הגיעו 2–4 שבועות", 15, 30, True),
    ("week", "הפסיקו להגיע בשבוע האחרון", 7, 14, True),
]  # members absent fewer days than the smallest bucket aren't shown

HEBREW_DAYS = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]

# Monthly attendance report (studio classes only, Zoom excluded)
MONTHLY_FROM = date(2026, 1, 1)
MONTHLY_MIN_SLOT_SESSIONS = 4  # "by day & time" view: skip one-off sessions
HEBREW_MONTHS_SHORT = ["ינו׳", "פבר׳", "מרץ", "אפר׳", "מאי", "יוני", "יולי", "אוג׳", "ספט׳", "אוק׳", "נוב׳", "דצמ׳"]

HEBREW_MONTHS = ["ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
                 "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"]


# --- data ---------------------------------------------------------------------

def fetch_bookings(arbox: ArboxClient, start: date, end: date) -> list[dict]:
    """bookingsReport allows at most 31 days per request."""
    rows: list[dict] = []
    cur = start
    while cur <= end:
        chunk_end = min(cur + timedelta(days=30), end)
        rows += arbox.report("bookingsReport", cur, chunk_end)
        cur = chunk_end + timedelta(days=1)
    return rows


def collect(arbox: ArboxClient, today: date, bookings: list[dict],
            memberships: list[dict]) -> tuple[list[dict], list[dict], str, int]:
    """Returns (absent members, active members, location name, how many came today)."""
    active = arbox.report("activeMembersReport")
    absent = {
        r["user_id"]: r
        for r in arbox.get_all(
            "reports/absenceReport",
            {"fromDate": today.isoformat(), "toDate": today.isoformat(), "group_by": "user"},
        )
    }

    since = (today - timedelta(days=30)).isoformat()
    visits_30: dict[int, int] = {}
    latest_booking: dict[int, dict] = {}
    for b in bookings:
        uid = b["user_id"]
        if since <= b["date"] <= today.isoformat() and not b.get("no_show"):
            visits_30[uid] = visits_30.get(uid, 0) + 1
        if uid not in latest_booking or b["date"] > latest_booking[uid]["date"]:
            latest_booking[uid] = b

    # Bookings cover about a month, so clients away for longer fall back to their newest membership.
    newest = {m["user_id"]: m for m in sorted(memberships, key=lambda m: m.get("created_at") or "")}

    members = []
    came_today = 0
    for m in active:
        uid = m["user_id"]
        a = absent.get(uid)
        if a is None:
            came_today += 1
            continue
        last = (a.get("last_seen") or "")[:10] or None
        membership = a.get("membership_name") or (latest_booking.get(uid) or newest.get(uid) or {}).get("membership_type_name") or ""
        members.append({
            "id": uid,
            "name": clean(m.get("full_name") or a.get("full_name")),
            "first": first_name(m),
            "phone": m.get("phone") or a.get("phone") or "",
            "last": last,
            "days": (today - date.fromisoformat(last)).days if last else None,
            "membership": clean(membership),
            "trial": "נסיון" in membership or "ניסיון" in membership,
            "debt": float(a.get("debt") or 0),
            "future": a.get("future_registration") == "yes",
            "allow_sms": bool(m.get("allow_sms")),
            "visits30": visits_30.get(uid, 0),
        })
    location = (active[0].get("location_name") if active else "") or ""
    return members, active, location, came_today


def birthdays(active: list[dict], today: date) -> list[dict]:
    rows = []
    for m in active:
        raw = (m.get("birthday") or "")[:10]
        try:
            born = date.fromisoformat(raw)
        except ValueError:
            continue
        this_year = safe_replace_year(born, today.year)
        upcoming = this_year if this_year >= today else safe_replace_year(born, today.year + 1)
        rows.append({
            "name": clean(m.get("full_name")),
            "first": first_name(m),
            "phone": m.get("phone") or "",
            "born": born,
            "month": born.month,
            "day": born.day,
            "age": today.year - born.year,  # the age she turns this calendar year
            "days_until": (upcoming - today).days,
            "passed": this_year < today,
        })
    rows.sort(key=lambda r: (r["month"], r["day"], r["name"]))
    return rows


def class_name(raw: str | None) -> str:
    """Drops the '*מגבת חובה' (towel required) tag so 'Powergym *מגבת חובה' and '*מגבת חובה Powergym' match."""
    return clean(re.sub(r"\*?\s*מגבת חובה\s*\*?", " ", raw or "")).strip("* ")


def type_name(raw: str | None) -> str:
    """Class type: also drops Kangoo's shoe-size split ('Kangoo מידות 36-38' -> 'Kangoo')."""
    return clean(re.sub(r"מידות\s*[\d\-–]+", " ", class_name(raw)))


def merge_sessions(sessions: list[dict], bookings: list[dict], today: date) -> list[dict]:
    """One row per class actually held: date, start, class type, participants (= bookings).

    Check-in isn't marked consistently at the studio, so bookings are the attendance measure.
    Sessions with nobody booked count as 0. Sessions of the same type at the same date and time
    (Kangoo's two shoe-size lists) are one class in the room, so they're merged and summed.
    """
    booked: dict[tuple, int] = {}
    for b in bookings:
        k = (b["date"], b["time"][:5], clean(b["class_name"]))
        booked[k] = booked.get(k, 0) + 1

    merged: dict[tuple, dict] = {}
    for s in sessions:
        d = date.fromisoformat(s["date"])
        if d > today:
            continue
        start = s["start_time"][:5]
        name = type_name(s["session_name"])
        row = merged.setdefault((s["date"], start, name), {
            "date": d, "start": start, "name": name, "count": 0, "cap": 0, "coach": "",
            "zoom": "zoom" in name.lower() or "זום" in name,
        })
        row["count"] += booked.get((s["date"], start, clean(s["session_name"])), 0)
        row["cap"] += s.get("max_participants") or 0
        row["coach"] = row["coach"] or ((s.get("staff_member") or {}).get("name") or "").strip()
    return list(merged.values())


def monthly_attendance(classes: list[dict], today: date) -> dict:
    """Average participants per class, per calendar month since MONTHLY_FROM. Zoom classes excluded."""
    months: list[tuple[int, int]] = []
    y, m = MONTHLY_FROM.year, MONTHLY_FROM.month
    while (y, m) <= (today.year, today.month):
        months.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    def summarize(groups: dict) -> dict:
        return {k: {mo: (sum(v) / len(v), len(v)) for mo, v in by_month.items()} for k, by_month in groups.items()}

    overall: dict[tuple, list[int]] = {}
    by_type: dict[str, dict[tuple, list[int]]] = {}
    by_slot: dict[tuple, dict[tuple, list[int]]] = {}
    for c in classes:
        mo = (c["date"].year, c["date"].month)
        if c["zoom"] or c["date"] < MONTHLY_FROM or mo not in months:
            continue
        overall.setdefault(mo, []).append(c["count"])
        by_type.setdefault(c["name"], {}).setdefault(mo, []).append(c["count"])
        weekday = (c["date"].weekday() + 1) % 7
        by_slot.setdefault((weekday, c["start"], c["name"]), {}).setdefault(mo, []).append(c["count"])

    types = summarize(by_type)
    slots = {k: v for k, v in summarize(by_slot).items()
             if sum(n for _, n in v.values()) >= MONTHLY_MIN_SLOT_SESSIONS}
    return {
        "months": months,
        "overall": {mo: (sum(v) / len(v), len(v)) for mo, v in overall.items()},
        # Most-held classes first.
        "types": sorted(types.items(), key=lambda kv: -sum(n for _, n in kv[1].values())),
        "slots": sorted(slots.items(), key=lambda kv: kv[0]),
        # The current month is still running unless today is its last day.
        "partial": (today.year, today.month) if (today + timedelta(days=1)).month == today.month else None,
    }


def safe_replace_year(d: date, year: int) -> date:
    try:
        return d.replace(year=year)
    except ValueError:  # Feb 29 in a non-leap year
        return d.replace(year=year, day=28)


def clean(s: str | None) -> str:
    return " ".join((s or "").split())


def first_name(m: dict) -> str:
    return clean(m.get("first_name")) or clean(m.get("full_name")).split(" ")[0]


def bucket_of(m: dict) -> str | None:
    if m["days"] is None:
        return "never"
    for key, _, lo, hi, _ in BUCKETS[1:]:
        if lo <= m["days"] <= hi:
            return key
    return None  # absent less than a week: not shown


# --- rendering helpers ----------------------------------------------------------

def wa_number(phone: str) -> str | None:
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("972"):
        return digits
    if digits.startswith("0") and len(digits) >= 9:
        return "972" + digits[1:]
    return None


def fmt_date(iso: str | None) -> str:
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d.%m.%y") if iso else ""


def contact_buttons(phone: str, first: str, template: str, kind: str) -> str:
    wa = wa_number(phone)
    out = []
    if wa:
        msg = template.replace("{שם}", first)
        out.append(
            f'<a class="btn wa" data-wa="{wa}" data-kind="{kind}" href="https://wa.me/{wa}?text={quote(msg)}" '
            f'target="_blank" rel="noopener">וואטסאפ</a>'
        )
    if phone:
        out.append(f'<a class="btn call" href="tel:{html.escape(phone)}">חיוג</a>')
    return "".join(out)


def badges_html(badges: list[str]) -> str:
    return '<div class="badges">' + "".join(badges) + "</div>" if badges else ""


# --- absence tab ----------------------------------------------------------------

def render_absence_card(m: dict) -> str:
    e = html.escape
    badges = []
    if m["trial"]:
        badges.append('<span class="badge trial">שיעורי ניסיון</span>')
    if m["debt"] > 0:
        badges.append(f'<span class="badge debt">חוב ₪{m["debt"]:,.0f}</span>')
    if m["future"]:
        badges.append('<span class="badge future">רשומה לשיעור עתידי</span>')
    if not m["phone"]:
        badges.append('<span class="badge muted">אין טלפון ב־Arbox</span>')
    elif not m["allow_sms"]:
        badges.append('<span class="badge muted">לא אישרה דיוור</span>')

    if m["days"] is None:
        when = "עוד לא הגיעה לשיעור"
        days_html = '<span class="days-num">—</span><span class="days-label">לא הגיעה</span>'
    else:
        when = f"ביקור אחרון {fmt_date(m['last'])}"
        days_html = f'<span class="days-num">{m["days"]}</span><span class="days-label">ימים</span>'

    visits = f'{m["visits30"]} שיעורים ב־30 הימים האחרונים' if m["visits30"] else "לא הגיעה ב־30 הימים האחרונים"
    return f"""
      <li class="card" data-name="{e(m['name'])}" data-first="{e(m['first'])}"
          data-trial="{int(m['trial'])}" data-debt="{int(m['debt'] > 0)}" data-future="{int(m['future'])}" data-visits="{m['visits30']}">
        <div class="days">{days_html}</div>
        <div class="info">
          <div class="name">{e(m['name'])}</div>
          <div class="meta">{when} · {e(m['membership']) or 'ללא מנוי'}</div>
          <div class="meta">{visits}</div>
          {badges_html(badges)}
        </div>
        <div class="actions">{contact_buttons(m['phone'], m['first'], ABSENCE_MESSAGE, 'absence')}</div>
      </li>"""


def render_absence(members: list[dict]) -> str:
    groups: dict[str, list[dict]] = {k: [] for k, *_ in BUCKETS}
    for m in members:
        key = bucket_of(m)
        if key:
            groups[key].append(m)
    for g in groups.values():
        g.sort(key=lambda m: (-(m["days"] or 0), m["name"]))

    tiles = []
    for key, title, *_ in BUCKETS:
        tiles.append(f'<a class="tile {key}" href="#b-{key}"><span class="tile-num">{len(groups[key])}</span>'
                     f'<span class="tile-label">{html.escape(title)}</span></a>')

    sections = []
    for key, title, _, _, is_open in BUCKETS:
        cards = "".join(render_absence_card(m) for m in groups[key]) or '<li class="empty">אין אף אחת כאן 🎉</li>'
        sections.append(f"""
    <details class="bucket {key}" id="b-{key}" {'open' if is_open else ''}>
      <summary><span class="dot"></span><h2>{html.escape(title)}</h2><span class="count" data-total="{len(groups[key])}">{len(groups[key])}</span></summary>
      <ul class="list">{cards}</ul>
    </details>""")

    return f"""
  <section class="panel" id="absence" aria-label="מי לא הגיעה">
    <nav class="tiles">{''.join(tiles)}</nav>

    <div class="tools" data-panel="absence">
      <input type="search" class="q" placeholder="חיפוש לפי שם…">
      <div class="chips" role="group" aria-label="סינונים">
        <button class="chip" data-filter="trial" aria-pressed="false">רק שיעורי ניסיון</button>
        <button class="chip" data-filter="debt" aria-pressed="false">רק עם חוב</button>
        <button class="chip" data-filter="nofuture" aria-pressed="false">בלי הרשמה עתידית</button>
        <button class="chip" data-filter="regular" aria-pressed="false">היו מגיעות קבוע (4+ בחודש)</button>
      </div>
      <details>
        <summary>עריכת הודעת הוואטסאפ</summary>
        <textarea class="msg" data-kind="absence" data-default="{html.escape(ABSENCE_MESSAGE)}">{html.escape(ABSENCE_MESSAGE)}</textarea>
        <p class="hint">{{שם}} יוחלף בשם הפרטי של כל מתאמנת. ההודעה נפתחת בוואטסאפ ונשלחת רק כשלוחצים שליחה.</p>
      </details>
    </div>
    {''.join(sections)}
  </section>"""


# --- birthdays tab --------------------------------------------------------------

def render_birthday_card(b: dict, today: date) -> str:
    e = html.escape
    badges = []
    if b["days_until"] == 0:
        badges.append('<span class="badge today">היום! 🎉</span>')
    elif not b["passed"] and b["days_until"] <= 7:
        badges.append(f'<span class="badge soon">בעוד {b["days_until"]} ימים</span>')
    if not b["phone"]:
        badges.append('<span class="badge muted">אין טלפון ב־Arbox</span>')
    cls = "card bday" + (" passed" if b["passed"] and b["month"] == today.month else "")
    if b["days_until"] == 0:
        cls += " is-today"
    return f"""
      <li class="{cls}" data-name="{e(b['name'])}" data-first="{e(b['first'])}">
        <div class="days"><span class="days-num">{b['day']}</span><span class="days-label">{HEBREW_MONTHS[b['month'] - 1]}</span></div>
        <div class="info">
          <div class="name">{e(b['name'])}</div>
          <div class="meta">חוגגת {b['age']} · {b['born'].strftime('%d.%m.%Y')}</div>
          {badges_html(badges)}
        </div>
        <div class="actions">{contact_buttons(b['phone'], b['first'], BIRTHDAY_MESSAGE, 'bday')}</div>
      </li>"""


def render_birthdays(rows: list[dict], total_active: int, today: date) -> str:
    upcoming = sorted((b for b in rows if b["days_until"] <= 7), key=lambda b: b["days_until"])
    upcoming_html = "".join(render_birthday_card(b, today) for b in upcoming) or \
        '<li class="empty">אין ימי הולדת בשבוע הקרוב</li>'

    by_month: dict[int, list[dict]] = {m: [] for m in range(1, 13)}
    for b in rows:
        by_month[b["month"]].append(b)

    # Months in order starting from the current one.
    order = [(today.month - 1 + i) % 12 + 1 for i in range(12)]
    chips = "".join(
        f'<button class="chip month-chip" data-month="{m}" aria-pressed="{str(m == today.month).lower()}">'
        f'{HEBREW_MONTHS[m - 1]} <span class="chip-n">{len(by_month[m])}</span></button>'
        for m in order
    )
    months = []
    for m in order:
        cards = "".join(render_birthday_card(b, today) for b in by_month[m]) or '<li class="empty">אין ימי הולדת החודש</li>'
        months.append(f"""
    <details class="bucket bmonth" id="m-{m}" data-month="{m}" {'open' if m == today.month else ''}>
      <summary><span class="dot"></span><h2>{HEBREW_MONTHS[m - 1]}{' (החודש)' if m == today.month else ''}</h2><span class="count">{len(by_month[m])}</span></summary>
      <ul class="list">{cards}</ul>
    </details>""")

    return f"""
  <section class="panel" id="birthdays" aria-label="ימי הולדת">
    <div class="bday-head">
      <h2 class="panel-title">ימי הולדת 🎂</h2>
      <p class="hint">{len(rows)} מתוך {total_active} המנויות הפעילות עם תאריך לידה ב־Arbox</p>
    </div>

    <details class="bucket soonlist" open>
      <summary><span class="dot"></span><h2>בשבוע הקרוב</h2><span class="count">{len(upcoming)}</span></summary>
      <ul class="list">{upcoming_html}</ul>
    </details>

    <div class="tools" data-panel="birthdays">
      <div class="chips months" role="group" aria-label="בחירת חודש">{chips}</div>
      <details>
        <summary>עריכת הודעת יום ההולדת</summary>
        <textarea class="msg" data-kind="bday" data-default="{html.escape(BIRTHDAY_MESSAGE)}">{html.escape(BIRTHDAY_MESSAGE)}</textarea>
        <p class="hint">{{שם}} יוחלף בשם הפרטי של כל מתאמנת.</p>
      </details>
    </div>
    {''.join(months)}
  </section>"""


# --- class attendance tab -------------------------------------------------------

def month_name(mo: tuple[int, int], short: bool = False) -> str:
    return (HEBREW_MONTHS_SHORT if short else HEBREW_MONTHS)[mo[1] - 1]


def render_attendance(data: dict, today: date) -> str:
    """A class picker and, for the picked class, a bar chart of its average participants per month.

    The chart is drawn in the browser from the embedded JSON (the published page needs JavaScript anyway).
    """
    e = html.escape
    months, partial = data["months"], data["partial"]

    def series(sid: str, label: str, by_month: dict) -> dict:
        return {
            "id": sid, "label": label,
            "v": [round(by_month[mo][0], 1) if mo in by_month else None for mo in months],
            "n": [by_month[mo][1] if mo in by_month else 0 for mo in months],
        }

    all_series = [series("all", "כל השיעורים בסטודיו", data["overall"])]
    type_opts = []
    for i, (name, by_month) in enumerate(data["types"]):
        all_series.append(series(f"t{i}", name, by_month))
        type_opts.append(f'<option value="t{i}">{e(name)}</option>')

    day_groups: dict[int, list[str]] = {}
    for i, ((wd, start, name), by_month) in enumerate(data["slots"]):
        all_series.append(series(f"s{i}", f"{name} · יום {HEBREW_DAYS[wd]} {start}", by_month))
        day_groups.setdefault(wd, []).append(f'<option value="s{i}">{start} · {e(name)}</option>')
    slot_opts = "".join(
        f'<optgroup label="שיעור קבוע · יום {HEBREW_DAYS[wd]}">{"".join(opts)}</optgroup>'
        for wd, opts in sorted(day_groups.items())
    )

    payload = {
        "months": [month_name(mo, short=True) for mo in months],
        "monthsFull": [f"{month_name(mo)} {mo[0]}" for mo in months],
        "partial": months.index(partial) if partial in months else -1,
        "series": all_series,
    }
    payload_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    partial_note = (f'<p class="hint">* {HEBREW_MONTHS[partial[1] - 1]} עדיין לא הסתיים: הנתונים עד {today.strftime("%d.%m")}.</p>'
                    if partial else "")

    return f"""
  <section class="panel" id="attendance" aria-label="ממוצע משתתפות בשיעור לפי חודש">
    <div class="bday-head">
      <h2 class="panel-title">ממוצע משתתפות בשיעור, לפי חודש</h2>
      <p class="hint">בחרי שיעור וראי כמה מתאמנות היו בו בממוצע בכל חודש מאז {HEBREW_MONTHS[MONTHLY_FROM.month - 1]} {MONTHLY_FROM.year}.
        בלי שיעורי זום. הספירה לפי הרשמות.</p>
    </div>

    <div class="tools picker">
      <label for="att-pick">שיעור</label>
      <select id="att-pick">
        <option value="all">כל השיעורים בסטודיו</option>
        <optgroup label="סוג שיעור (כל המועדים)">{''.join(type_opts)}</optgroup>
        {slot_opts}
      </select>
    </div>

    <figure class="chart">
      <figcaption id="att-title"></figcaption>
      <div class="bars" id="att-bars" role="img"></div>
      <p class="chart-sum" id="att-sum"></p>
    </figure>
    {partial_note}
    <p class="hint">"שיעור קבוע" = אותו שיעור באותו יום ושעה, שהתקיים לפחות {MONTHLY_MIN_SLOT_SESSIONS} פעמים.
      Kangoo נספר כשיעור אחד (שתי רשימות המידות מאוחדות).</p>
    <script type="application/json" id="att-data">{payload_json}</script>
  </section>"""


# --- joining & leaving tab ------------------------------------------------------

def membership_kind(m: dict, types: dict) -> str:
    """paid / trial / single (one-time entry) / freefit. Only paid memberships count as membership."""
    name = m.get("membership_type_name") or ""
    mtype = (types.get(m.get("membership_type_id")) or {}).get("type")
    if "FreeFit" in name:
        return "freefit"
    if mtype == "trial" or "נסיון" in name or "ניסיון" in name:
        return "trial"
    if mtype == "onetime" or "חד פעמית" in name:
        return "single"
    return "paid"


def join_leave(memberships: list[dict], types: dict, users: list[dict], today: date) -> list[dict]:
    """Per complete month since MONTHLY_FROM: active members on the 1st, who joined (new / returning) and who left.

    Each client's paid memberships are merged into continuous spells; a gap of up to JOIN_LEAVE_GRACE_DAYS
    between memberships is a late renewal, not leaving and rejoining. A spell starting in the month is a
    join (new if it's her first paid spell ever, otherwise returning); a spell ending in it is a leave.
    A month's leaving count is final only once the grace period after its last day has passed.
    Each month also carries the clients behind its numbers (names, phone, membership) for the names list.
    """
    people = {u["user_id"]: u for u in users}
    by_user: dict[int, list[tuple[date, date, dict]]] = {}
    for m in memberships:
        if str(m.get("cancelled")) == "1" or membership_kind(m, types) != "paid":
            continue
        try:
            start, end = date.fromisoformat(m["start_date"][:10]), date.fromisoformat(m["end_date"][:10])
        except (TypeError, ValueError):
            continue
        by_user.setdefault(m["user_id"], []).append((start, end, m))

    grace = timedelta(days=JOIN_LEAVE_GRACE_DAYS)
    spells: list[list[dict]] = []  # per client: continuous paid spells, oldest first
    for periods in by_user.values():
        periods.sort(key=lambda p: (p[0], p[1]))
        merged = [{"start": periods[0][0], "end": periods[0][1], "first_m": periods[0][2], "last_m": periods[0][2]}]
        for start, end, m in periods[1:]:
            cur = merged[-1]
            if start <= cur["end"] + grace:
                if end >= cur["end"]:
                    cur["end"], cur["last_m"] = end, m
            else:
                merged.append({"start": start, "end": end, "first_m": m, "last_m": m})
        spells.append(merged)

    def person(m: dict) -> dict:
        u = people.get(m["user_id"]) or {}
        return {
            "name": clean(u.get("full_name") or m.get("full_name")),
            "first": first_name(u) if u else clean(m.get("full_name")).split(" ")[0],
            "phone": u.get("phone") or m.get("phone") or "",
        }

    rows = []
    y, mo = MONTHLY_FROM.year, MONTHLY_FROM.month
    while (y, mo) < (today.year, today.month):  # complete months only
        first = date(y, mo, 1)
        last = date(y + mo // 12, mo % 12 + 1, 1) - timedelta(days=1)
        active = 0
        names: dict[str, list[dict]] = {"new": [], "returning": [], "left": []}
        for merged in spells:
            if any(sp["start"] <= first <= sp["end"] for sp in merged):
                active += 1
            for i, sp in enumerate(merged):
                if first <= sp["start"] <= last:
                    item = {**person(sp["first_m"]), "date": sp["start"],
                            "membership": clean(sp["first_m"].get("membership_type_name"))}
                    if i == 0:
                        names["new"].append(item)
                    else:
                        names["returning"].append({**item, "away": (sp["start"] - merged[i - 1]["end"]).days})
                if first <= sp["end"] <= last:
                    names["left"].append({**person(sp["last_m"]), "date": sp["end"],
                                          "membership": clean(sp["last_m"].get("membership_type_name")),
                                          "since": sp["start"], "came_back": i + 1 < len(merged)})
        for group in names.values():
            group.sort(key=lambda x: (x["date"], x["name"]))
        new, returning, left = len(names["new"]), len(names["returning"]), len(names["left"])
        rows.append({
            "month": (y, mo), "active": active, "new": new, "returning": returning, "left": left,
            "join_pct": (new + returning) / active * 100 if active else 0.0,
            "leave_pct": left / active * 100 if active else 0.0,
            "final": last + grace < today, "names": names,
        })
        y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    return rows


def duration_he(days: int) -> str:
    """Hebrew length of time: 'שבועיים', '5 חודשים', 'שנתיים'..."""
    months = round(days / 30.4)
    if months < 1:
        return f"{days} ימים"
    if months < 24:
        return {1: "חודש אחד", 2: "חודשיים"}.get(months, f"{months} חודשים")
    years = round(days / 365)
    return "שנתיים" if years == 2 else f"{years} שנים"


def render_jl_card(item: dict, group: str) -> str:
    e = html.escape
    badges = []
    if group == "returning":
        badges.append(f'<span class="badge">חזרה אחרי הפסקה של {duration_he(item["away"])}</span>')
    if group == "left":
        badges.append(f'<span class="badge muted">הייתה מנויה ברצף {duration_he((item["date"] - item["since"]).days)}</span>')
        if item["came_back"]:
            badges.append('<span class="badge">חזרה מאז</span>')
    if not item["phone"]:
        badges.append('<span class="badge muted">אין טלפון ב־Arbox</span>')
    label = {"new": "הצטרפה", "returning": "חזרה", "left": "המנוי נגמר"}[group]
    return f"""
        <li class="card" data-first="{e(item['first'])}">
          <div class="days"><span class="days-num">{item['date']:%d.%m}</span><span class="days-label">{label}</span></div>
          <div class="info">
            <div class="name">{e(item['name'])}</div>
            <div class="meta">{e(item['membership'])}</div>
            {badges_html(badges)}
          </div>
          <div class="actions">{contact_buttons(item['phone'], item['first'], JL_MESSAGES[group][1], 'jl-' + group)}</div>
        </li>"""


def render_jl_names(r: dict, title: str) -> str:
    key = f"{r['month'][0]}-{r['month'][1]:02d}"
    groups = []
    for group, heading in (("new", "חדשות"), ("returning", "חוזרות"), ("left", "עזבו")):
        items = r["names"][group]
        cards = "".join(render_jl_card(i, group) for i in items) or '<li class="empty">אין</li>'
        groups.append(f"""
      <details class="bucket jl-g-{group}" data-group="{group}" open>
        <summary><span class="dot"></span><h2>{heading}</h2><span class="count">{len(items)}</span></summary>
        <ul class="list">{cards}</ul>
      </details>""")
    note = "" if r["final"] else '<p class="hint">* רשימת העוזבות עדיין לא סופית: חלקן עוד יכולות לחדש.</p>'
    return f"""
    <div class="jl-names" id="jl-names-{key}" data-month="{key}">
      <div class="jl-names-head"><h3>{title}</h3><button type="button" class="btn jl-close">סגירה</button></div>
      {note}{''.join(groups)}
    </div>"""


def render_join_leave(rows: list[dict], today: date) -> str:
    e = html.escape
    head = """
  <section class="panel" id="joinleave" aria-label="הצטרפות ועזיבה">
    <div class="bday-head">
      <h2 class="panel-title">הצטרפות ועזיבה, לפי חודש</h2>"""
    if not rows:
        return head + '<p class="hint">הנתון הראשון יופיע בסוף החודש הראשון.</p></div></section>'

    def full(r: dict) -> str:
        return f"{HEBREW_MONTHS[r['month'][1] - 1]} {r['month'][0]}"

    def pct(v: float) -> str:
        return f"{v:.1f}%"

    def signed(n: int) -> str:
        return f"{n:+d}" if n else "0"

    def key(r: dict) -> str:
        return f"{r['month'][0]}-{r['month'][1]:02d}"

    join_row = rows[-1]
    leave_row = next((r for r in reversed(rows) if r["final"]), rows[0])
    joined = join_row["new"] + join_row["returning"]
    net = leave_row["new"] + leave_row["returning"] - leave_row["left"]
    leave_note = ("" if leave_row is join_row else
                  f" · {HEBREW_MONTHS[join_row['month'][1] - 1]} ייסגר ב־"
                  f"{(date(today.year, today.month, 1) + timedelta(days=JOIN_LEAVE_GRACE_DAYS)):%d.%m}")
    tiles = f"""
    <div class="tiles jl-tiles">
      <button type="button" class="tile jl-join" data-open="{key(join_row)}" data-group="new"><span class="tile-num">{pct(join_row['join_pct'])}</span>
        <span class="tile-label">הצטרפו ב{full(join_row)}: {joined} מתאמנות
          ({join_row['new']} חדשות, {join_row['returning']} חוזרות)</span><span class="tile-more">לרשימת השמות ›</span></button>
      <button type="button" class="tile jl-leave" data-open="{key(leave_row)}" data-group="left"><span class="tile-num">{pct(leave_row['leave_pct'])}</span>
        <span class="tile-label">עזבו ב{full(leave_row)}: {leave_row['left']} מתאמנות{leave_note}</span><span class="tile-more">לרשימת השמות ›</span></button>
      <button type="button" class="tile jl-net" data-open="{key(leave_row)}"><span class="tile-num" dir="ltr">{signed(net)}</span>
        <span class="tile-label">שינוי נטו ב{full(leave_row)} (הצטרפו פחות עזבו)</span><span class="tile-more">לרשימת השמות ›</span></button>
    </div>"""

    peak = max([r["join_pct"] for r in rows] + [r["leave_pct"] for r in rows] + [1.0])
    step = 5 if peak <= 20 else 10
    top = max(peak, step)
    ticks = list(range(step, int(top) + 1, step))
    # light gridlines in every month's track, labelled once in an axis column at the end
    grid = ", ".join(f"linear-gradient(to top, transparent calc({t / top * 100:.2f}% - 1px), var(--line) calc({t / top * 100:.2f}% - 1px), "
                     f"var(--line) {t / top * 100:.2f}%, transparent {t / top * 100:.2f}%)" for t in ticks)
    axis = ('<div class="bar-col jl-axis" aria-hidden="true"><div class="bar-track">'
            + "".join(f'<span style="bottom:{t / top * 100:.2f}%">{t}%</span>' for t in ticks)
            + '</div><span class="bar-x">&nbsp;</span></div>')
    cols = []
    for r in rows:
        name = HEBREW_MONTHS_SHORT[r["month"][1] - 1]
        mark = "" if r["final"] else "*"
        join_tip = (f"{full(r)}: הצטרפו {r['new'] + r['returning']} ({pct(r['join_pct'])}), "
                    f"{r['new']} חדשות ו־{r['returning']} חוזרות, מתוך {r['active']} פעילות")
        leave_tip = (f"{full(r)}: עזבו {r['left']} ({pct(r['leave_pct'])}) מתוך {r['active']} פעילות"
                     + ("" if r["final"] else ", עדיין לא סופי"))
        cols.append(
            f'<div class="bar-col"><div class="bar-track jl-pair">'
            f'<div class="bar jl-b-join" style="height:{r["join_pct"] / top * 100:.1f}%" title="{e(join_tip)}"></div>'
            f'<div class="bar jl-b-leave{"" if r["final"] else " partial"}" style="height:{r["leave_pct"] / top * 100:.1f}%" '
            f'title="{e(leave_tip)}"></div></div><span class="bar-x">{name}{mark}</span></div>')

    table_rows = "".join(
        f"<tr data-open=\"{key(r)}\" tabindex=\"0\" role=\"button\" aria-label=\"שמות {full(r)}\">"
        f"<th scope=\"row\">{full(r)}{'' if r['final'] else '*'} <span class=\"jl-go\">›</span></th><td>{r['active']}</td>"
        f"<td>{r['new']}</td><td>{r['returning']}</td><td>{r['left']}</td>"
        f"<td>{pct(r['join_pct'])}</td><td>{pct(r['leave_pct'])}</td>"
        f"<td dir=\"ltr\">{signed(r['new'] + r['returning'] - r['left'])}</td></tr>"
        for r in reversed(rows))
    editors = "".join(
        f'<label class="hint">{label}</label>'
        f'<textarea class="msg" data-kind="jl-{group}" data-default="{e(text)}">{e(text)}</textarea>'
        for group, (label, text) in JL_MESSAGES.items()
    )
    provisional = ("" if all(r["final"] for r in rows) else
                   f'<p class="hint">* העזיבה בחודש הזה עדיין לא סופית: מי שסיימה מנוי בסוף החודש יכולה עוד לחדש '
                   f'(ממתינים {JOIN_LEAVE_GRACE_DAYS} יום).</p>')

    return head + f"""
      <p class="hint">האחוזים מתוך המנויות הפעילות ב־1 לחודש. נספרים רק מנויים וכרטיסיות בתשלום
        (בלי שיעורי ניסיון, כניסות חד פעמיות ו־FreeFit).
        <b>עזבה</b> = המנוי הסתיים ולא נקנה מנוי חדש תוך {JOIN_LEAVE_GRACE_DAYS} יום.
        <b>חוזרת</b> = מתאמנת שהייתה בעבר, עזבה וחזרה.</p>
    </div>
    {tiles}
    <figure class="chart jl-chart">
      <figcaption>אחוז הצטרפות ואחוז עזיבה בכל חודש</figcaption>
      <div class="legend"><span><i class="sw jl-b-join"></i>הצטרפו</span><span><i class="sw jl-b-leave"></i>עזבו</span></div>
      <div class="bars" role="img" style="--grid: {grid}" aria-label="אחוז הצטרפות ואחוז עזיבה לפי חודש. המספרים המלאים בטבלה מתחת.">{''.join(cols)}{axis}</div>
    </figure>
    {provisional}
    <details class="tools jl-table" open>
      <summary>כל המספרים</summary>
      <p class="hint">לחצי על חודש כדי לראות מי הצטרפה ומי עזבה.</p>
      <table>
        <thead><tr><th scope="col">חודש</th><th scope="col">פעילות ב־1</th><th scope="col">חדשות</th>
          <th scope="col">חוזרות</th><th scope="col">עזבו</th><th scope="col">הצטרפות</th><th scope="col">עזיבה</th>
          <th scope="col">נטו</th></tr></thead>
        <tbody>{table_rows}</tbody>
      </table>
    </details>
    <div class="tools" data-panel="joinleave">
      <details>
        <summary>עריכת הודעות הוואטסאפ</summary>
        {editors}
        <p class="hint">{{שם}} יוחלף בשם הפרטי של המתאמנת.</p>
      </details>
    </div>
    {''.join(render_jl_names(r, full(r)) for r in reversed(rows))}
  </section>"""


# --- tasks tab ------------------------------------------------------------------

def open_tasks(tasks: list[dict], users: list[dict], today: date) -> list[dict]:
    """Open Arbox tasks, with the client's phone and first name filled in from the users list."""
    people = {u["user_id"]: u for u in users}
    rows = []
    for t in tasks:
        if str(t.get("done")) == "1":
            continue
        when = datetime.strptime(t["reminder_time"][:16], "%Y-%m-%d %H:%M")
        desc = t.get("description") or ""
        m = TASK_REF_RE.search(desc)
        person = people.get(t.get("user_id")) or {}
        rows.append({
            "id": t["task_id"],
            "kind": m.group(1) if m and m.group(1) in TASK_MESSAGES else "other",
            "text": TASK_REF_RE.sub("", desc).strip(),
            "type": t.get("task_type") or "",
            "name": clean(t.get("full_name") or person.get("full_name")) or "משימה כללית",
            "first": clean(person.get("first_name")) or clean(t.get("full_name")).split(" ")[0] if (person or t.get("full_name")) else "",
            "phone": t.get("phone") or person.get("phone") or "",
            "staff": clean(t.get("staff_member")),
            "when": when,
            "days": (when.date() - today).days,
        })
    rows.sort(key=lambda r: (r["when"], r["name"]))
    return rows


def render_task_card(t: dict) -> str:
    e = html.escape
    if t["days"] < 0:
        label = "באיחור" if t["days"] == -1 else f"באיחור {-t['days']} ימים"
    elif t["days"] == 0:
        label = "היום"
    else:
        label = "מחר" if t["days"] == 1 else f"בעוד {t['days']} ימים"
    badges = [f'<span class="badge">{e(TASK_MESSAGES[t["kind"]][0] if t["kind"] != "other" else t["type"])}</span>']
    if t["staff"]:
        badges.append(f'<span class="badge muted">אחראית: {e(t["staff"])}</span>')
    if not t["phone"] and t["name"] != "משימה כללית":
        badges.append('<span class="badge muted">אין טלפון ב־Arbox</span>')
    return f"""
      <li class="card" data-first="{e(t['first'])}">
        <div class="days"><span class="days-num">{t['when']:%d.%m}</span><span class="days-label">{label}</span></div>
        <div class="info">
          <div class="name">{e(t['name'])}</div>
          {f'<div class="meta">{e(t["text"])}</div>' if t['text'] else ''}
          {badges_html(badges)}
        </div>
        <div class="actions">{contact_buttons(t['phone'], t['first'], TASK_MESSAGES[t['kind']][1], 'task-' + t['kind'])}</div>
      </li>"""


def render_tasks(tasks: list[dict]) -> str:
    groups = [
        ("overdue", "באיחור", [t for t in tasks if t["days"] < 0]),
        ("today", "להיום", [t for t in tasks if t["days"] == 0]),
        ("upcoming", f"בשבועיים הקרובים", [t for t in tasks if t["days"] > 0]),
    ]
    sections = []
    for key, title, items in groups:
        cards = "".join(render_task_card(t) for t in items) or '<li class="empty">אין משימות כאן 🎉</li>'
        sections.append(f"""
    <details class="bucket tasks-{key}" open>
      <summary><span class="dot"></span><h2>{title}</h2><span class="count">{len(items)}</span></summary>
      <ul class="list">{cards}</ul>
    </details>""")
    editors = "".join(
        f'<label class="hint">{label}</label>'
        f'<textarea class="msg" data-kind="task-{kind}" data-default="{html.escape(text)}">{html.escape(text)}</textarea>'
        for kind, (label, text) in TASK_MESSAGES.items() if kind != "other"
    )
    return f"""
  <section class="panel" id="tasks" aria-label="משימות">
    <div class="bday-head">
      <h2 class="panel-title">משימות פתוחות</h2>
      <p class="hint">המשימות נוצרות אוטומטית ב־Arbox: חידוש מנוי לפני סיום, שיחה עם ליד חדש, וסיום שיעורי ניסיון בלי רכישה.
        מסמנים "בוצע" ב־Arbox (לא מוחקים), והמשימה תיעלם מכאן בעדכון הבא.</p>
    </div>
    <div class="tools" data-panel="tasks">
      <details>
        <summary>עריכת הודעות הוואטסאפ</summary>
        {editors}
        <p class="hint">{{שם}} יוחלף בשם הפרטי של המתאמנת.</p>
      </details>
    </div>
    {''.join(sections)}
  </section>"""


# --- page -----------------------------------------------------------------------

def render(members: list[dict], active: list[dict], monthly: dict, tasks: list[dict], joins: list[dict],
           location: str, today: date, generated: datetime) -> str:
    bdays = birthdays(active, today)
    this_month = sum(1 for b in bdays if b["month"] == today.month)
    return TEMPLATE.format(
        tasks=render_tasks(tasks),
        tasks_due=sum(1 for t in tasks if t["days"] <= 0),
        attendance=render_attendance(monthly, today),
        joinleave=render_join_leave(joins, today),
        location=html.escape(location),
        total=len(active),
        updated=generated.strftime("%d.%m.%Y %H:%M"),
        absent_week=sum(1 for m in members if bucket_of(m)),
        bday_month=this_month,
        absence=render_absence(members),
        birthdays=render_birthdays(bdays, len(active), today),
    )


TEMPLATE = """<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>דשבורד הסטודיו</title>
<style>
  :root {{
    --bg: #f6f4f1; --surface: #ffffff; --ink: #1d1b19; --ink-2: #6b6560; --line: #e7e2dc;
    --never: #7c3aed; --month: #b91c1c; --weeks: #d97706; --week: #0e7490; --recent: #78716c; --ok: #15803d;
    --bday: #db2777; --wa: #128c7e; --chip: #efebe6; --shadow: 0 1px 2px rgba(0,0,0,.05), 0 2px 8px rgba(0,0,0,.04);
    --seq: #2370cd; --on-seq: #ffffff;
    --join: #257de0; --leave: #f47230;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #151412; --surface: #1f1d1b; --ink: #f2efeb; --ink-2: #a8a19a; --line: #2f2c29;
      --never: #a78bfa; --month: #f87171; --weeks: #fbbf24; --week: #22d3ee; --recent: #a8a29e; --ok: #4ade80;
      --bday: #f472b6; --wa: #25d366; --chip: #2a2724; --shadow: none;
      --seq: #519ced; --on-seq: #0b0b0b;
      --join: #338ced; --leave: #e76624;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--ink);
    font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Arial, sans-serif; }}
  .wrap {{ max-width: 860px; margin: 0 auto; padding: 20px 16px 48px; }}
  header h1 {{ font-size: 24px; margin: 0 0 2px; letter-spacing: -.01em; }}
  header p {{ margin: 0; color: var(--ink-2); font-size: 13px; }}

  .tabs {{ display: flex; gap: 4px; margin: 16px 0 4px; background: var(--chip); padding: 4px; border-radius: 12px; }}
  .tab {{ flex: 1; text-align: center; text-decoration: none; color: var(--ink-2); font-weight: 600; font-size: 14.5px;
    padding: 9px 8px; border-radius: 9px; }}
  .tab[aria-selected=true] {{ background: var(--surface); color: var(--ink); box-shadow: var(--shadow); }}
  .tab .n {{ font-weight: 500; font-size: 12.5px; color: var(--ink-2); }}
  .js .panel[hidden] {{ display: none; }}
  .panel {{ padding-top: 8px; }}
  .panel + .panel {{ margin-top: 32px; }}
  .js .panel + .panel {{ margin-top: 0; }}

  .tiles {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 10px 0 18px; }}
  .tile {{ background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px;
    text-decoration: none; color: inherit; display: flex; flex-direction: column; box-shadow: var(--shadow);
    border-top: 3px solid var(--c, var(--ink-2)); }}
  .tile-num {{ font-size: 26px; font-weight: 700; font-variant-numeric: tabular-nums; color: var(--c); }}
  .tile-label {{ font-size: 12.5px; color: var(--ink-2); line-height: 1.25; }}
  .ok {{ --c: var(--ok); }} .never {{ --c: var(--never); }} .month {{ --c: var(--month); }}
  .weeks {{ --c: var(--weeks); }} .week {{ --c: var(--week); }} .recent {{ --c: var(--recent); }}
  .bmonth, .soonlist, .bday {{ --c: var(--bday); }}
  .tasks-overdue {{ --c: var(--month); }} .tasks-today {{ --c: var(--weeks); }} .tasks-upcoming {{ --c: var(--week); }}
  #tasks .days-num {{ font-size: 17px; }}
  .tools label.hint {{ display: block; margin-top: 8px; }}

  /* Attendance: class picker + monthly bar chart (single series, one hue) */
  .picker label {{ display: block; font-size: 13px; color: var(--ink-2); margin-bottom: 4px; }}
  .picker select {{ width: 100%; font: inherit; font-size: 16px; color: var(--ink); background: var(--bg);
    border: 1px solid var(--line); border-radius: 8px; padding: 9px 10px; }}
  .chart {{ margin: 0 0 10px; background: var(--surface); border: 1px solid var(--line); border-radius: 12px;
    padding: 14px 12px 10px; box-shadow: var(--shadow); }}
  .chart figcaption {{ font-size: 15px; font-weight: 650; margin-bottom: 2px; }}
  .bars {{ display: flex; gap: 2px; align-items: stretch; height: 200px; padding-top: 22px; }}
  .bar-col {{ flex: 1; min-width: 0; display: flex; flex-direction: column; align-items: center; }}
  .bar-track {{ flex: 1; width: 100%; display: flex; flex-direction: column; justify-content: flex-end; align-items: center;
    border-bottom: 1px solid var(--line); }}
  .bar {{ position: relative; width: min(70%, 30px); background: var(--seq); border-radius: 4px 4px 0 0; min-height: 2px; }}
  .bar.partial {{ background: repeating-linear-gradient(135deg, var(--seq) 0 4px, color-mix(in srgb, var(--seq) 45%, transparent) 4px 7px); }}
  .bar-col:hover .bar {{ filter: brightness(1.15); }}
  .bar-v {{ position: absolute; bottom: 100%; left: 50%; transform: translateX(-50%); margin-bottom: 3px;
    font-size: 11.5px; font-weight: 600; color: var(--ink); font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .bar-none {{ font-size: 12px; color: var(--ink-2); margin-bottom: 4px; }}
  .bar-x {{ font-size: 11px; color: var(--ink-2); margin-top: 4px; white-space: nowrap; }}
  .chart-sum {{ font-size: 13px; color: var(--ink-2); margin: 10px 0 0; }}
  .chart-sum b {{ color: var(--ink); font-variant-numeric: tabular-nums; }}
  /* Joining & leaving: two series side by side per month (categorical slots 1-2), table view below */
  .jl-tiles {{ grid-template-columns: repeat(3, 1fr); }}
  .jl-tiles .tile-num {{ color: var(--ink); }}
  .jl-join {{ --c: var(--join); }} .jl-leave {{ --c: var(--leave); }} .jl-net {{ --c: var(--ink-2); }}
  .legend {{ display: flex; gap: 14px; font-size: 13px; color: var(--ink-2); margin: 4px 0 2px; }}
  .legend span {{ display: inline-flex; align-items: center; gap: 6px; }}
  .sw {{ width: 10px; height: 10px; border-radius: 3px; display: inline-block; }}
  .jl-pair {{ flex-direction: row; align-items: flex-end; justify-content: center; gap: 2px; background: var(--grid); }}
  .jl-axis {{ flex: 0 0 30px; }}
  .jl-axis .bar-track {{ position: relative; border-bottom-color: transparent; }}
  .jl-axis .bar-track span {{ position: absolute; inset-inline-start: 4px; transform: translateY(50%); font-size: 10.5px;
    color: var(--ink-2); font-variant-numeric: tabular-nums; direction: ltr; }}
  .jl-pair .bar {{ width: min(38%, 14px); }}
  .jl-b-join {{ background: var(--join); }} .jl-b-leave {{ background: var(--leave); }}
  .jl-pair .bar.jl-b-leave.partial {{ background: repeating-linear-gradient(135deg, var(--leave) 0 4px,
    color-mix(in srgb, var(--leave) 40%, transparent) 4px 7px); }}
  .jl-pair .bar:hover {{ filter: brightness(1.15); }}
  button.tile {{ font: inherit; text-align: start; cursor: pointer; }}
  button.tile:hover {{ border-color: var(--c); }}
  .tile-more {{ font-size: 12px; color: var(--ink-2); margin-top: 4px; }}
  .jl-table tbody tr {{ cursor: pointer; }}
  .jl-table tbody tr:hover, .jl-table tbody tr[aria-pressed=true] {{ background: var(--chip); }}
  .jl-go {{ color: var(--ink-2); font-weight: 400; }}
  .jl-g-new, .jl-g-returning {{ --c: var(--join); }} .jl-g-left {{ --c: var(--leave); }}
  .jl-names {{ margin-top: 18px; scroll-margin-top: 12px; }}
  .js .jl-names {{ display: none; }}
  .js .jl-names.open {{ display: block; }}
  .jl-names-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
  .jl-names-head h3 {{ margin: 0; font-size: 19px; }}
  .jl-names-head .btn {{ flex: none; }}
  .jl-names .bucket {{ scroll-margin-top: 12px; }}
  .jl-table table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; font-variant-numeric: tabular-nums; margin-top: 8px; }}
  .jl-table th, .jl-table td {{ padding: 5px 4px; text-align: center; border-bottom: 1px solid var(--line); }}
  .jl-table thead th {{ font-size: 12px; color: var(--ink-2); font-weight: 600; }}
  .jl-table tbody th {{ text-align: right; font-weight: 600; white-space: nowrap; }}
  @media (max-width: 520px) {{ .bar-v {{ font-size: 10px; }} .bar-x {{ font-size: 10px; }} }}

  .tools {{ display: none; background: var(--surface); border: 1px solid var(--line); border-radius: 12px;
    padding: 12px; margin-bottom: 14px; box-shadow: var(--shadow); }}
  .js .tools {{ display: block; }}
  .tools input[type=search], .tools textarea {{ width: 100%; font: inherit; color: var(--ink); background: var(--bg);
    border: 1px solid var(--line); border-radius: 8px; padding: 8px 10px; }}
  .tools textarea {{ min-height: 56px; resize: vertical; margin-top: 4px; }}
  .chips {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 10px 0 2px; }}
  .chips.months {{ margin-top: 0; }}
  .chip {{ font: inherit; font-size: 13px; border: 1px solid var(--line); background: var(--chip); color: var(--ink);
    border-radius: 999px; padding: 5px 12px; cursor: pointer; }}
  .chip[aria-pressed=true] {{ background: var(--ink); color: var(--bg); border-color: var(--ink); }}
  .chip-n {{ opacity: .6; font-size: 12px; }}
  .tools details summary {{ cursor: pointer; font-size: 13px; color: var(--ink-2); margin-top: 10px; }}
  .hint {{ font-size: 12px; color: var(--ink-2); margin: 4px 0 0; }}

  .bday-head {{ margin: 6px 0 8px; }}
  .panel-title {{ font-size: 20px; margin: 0; }}
  .bucket {{ margin-bottom: 12px; }}
  .bucket > summary {{ list-style: none; display: flex; align-items: center; gap: 8px; cursor: pointer;
    padding: 10px 4px; position: sticky; top: 0; background: var(--bg); z-index: 1; }}
  .bucket > summary::-webkit-details-marker {{ display: none; }}
  .bucket > summary h2 {{ font-size: 17px; margin: 0; flex: 1; }}
  .dot {{ width: 10px; height: 10px; border-radius: 50%; background: var(--c); flex: none; }}
  .count {{ font-size: 13px; color: var(--ink-2); background: var(--chip); border-radius: 999px; padding: 1px 10px;
    font-variant-numeric: tabular-nums; }}
  .bucket > summary::after {{ content: "▾"; color: var(--ink-2); transition: transform .15s; }}
  .bucket:not([open]) > summary::after {{ transform: rotate(90deg); }}
  .list {{ list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }}
  .card {{ display: grid; grid-template-columns: 56px 1fr auto; gap: 12px; align-items: center;
    background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; box-shadow: var(--shadow); }}
  .card.passed {{ opacity: .55; }}
  .card.is-today {{ border-color: var(--bday); box-shadow: 0 0 0 1px var(--bday); }}
  .days {{ text-align: center; border-left: 1px solid var(--line); padding-left: 10px; }}
  .days-num {{ display: block; font-size: 22px; font-weight: 700; color: var(--c); font-variant-numeric: tabular-nums; line-height: 1.1; }}
  .days-label {{ font-size: 11px; color: var(--ink-2); }}
  .name {{ font-weight: 650; font-size: 15.5px; }}
  .meta {{ font-size: 12.5px; color: var(--ink-2); }}
  .badges {{ display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }}
  .badge {{ font-size: 11.5px; border-radius: 6px; padding: 1px 7px; background: var(--chip); color: var(--ink-2); }}
  .badge.trial {{ background: color-mix(in srgb, var(--never) 15%, transparent); color: var(--never); }}
  .badge.debt {{ background: color-mix(in srgb, var(--month) 15%, transparent); color: var(--month); }}
  .badge.future {{ background: color-mix(in srgb, var(--ok) 15%, transparent); color: var(--ok); }}
  .badge.today, .badge.soon {{ background: color-mix(in srgb, var(--bday) 15%, transparent); color: var(--bday); font-weight: 600; }}
  .actions {{ display: flex; flex-direction: column; gap: 6px; }}
  .btn {{ font-size: 13px; text-decoration: none; text-align: center; border-radius: 8px; padding: 6px 12px; white-space: nowrap;
    border: 1px solid var(--line); color: var(--ink); background: var(--chip); }}
  .btn.wa {{ background: var(--wa); border-color: var(--wa); color: #fff; font-weight: 600; }}
  .empty {{ color: var(--ink-2); padding: 8px 4px; }}
  .hidden {{ display: none !important; }}
  footer {{ margin-top: 28px; font-size: 12px; color: var(--ink-2); }}
  @media (max-width: 520px) {{
    .tiles {{ grid-template-columns: repeat(2, 1fr); }}
    .jl-tiles {{ grid-template-columns: repeat(3, 1fr); }}
    .jl-tiles .tile-num {{ font-size: 21px; }}
    .card {{ grid-template-columns: 48px 1fr; }}
    .actions {{ grid-column: 1 / -1; flex-direction: row; }}
    .actions:empty {{ display: none; }}
    .actions .btn {{ flex: 1; padding: 8px; }}
  }}
</style>
</head>
<body>
<div class="wrap" id="top">
  <header>
    <h1>דשבורד הסטודיו</h1>
    <p>{location} · {total} מנויות פעילות · נתונים נכונים ל־{updated}</p>
  </header>

  <nav class="tabs" role="tablist">
    <a class="tab" role="tab" href="#tasks" data-tab="tasks" aria-selected="true">משימות <span class="n">({tasks_due})</span></a>
    <a class="tab" role="tab" href="#absence" data-tab="absence" aria-selected="false">מי לא הגיעה <span class="n">({absent_week})</span></a>
    <a class="tab" role="tab" href="#birthdays" data-tab="birthdays" aria-selected="false">ימי הולדת <span class="n">({bday_month} החודש)</span></a>
    <a class="tab" role="tab" href="#attendance" data-tab="attendance" aria-selected="false">ממוצע הגעה</a>
    <a class="tab" role="tab" href="#joinleave" data-tab="joinleave" aria-selected="false">הצטרפות ועזיבה</a>
  </nav>

  {tasks}
  {absence}
  {birthdays}
  {attendance}
  {joinleave}

  <footer>הקובץ נוצר אוטומטית מנתוני Arbox. כולל פרטי לקוחות, לא להעביר הלאה.</footer>
</div>
<script>
(function () {{
  document.documentElement.classList.add("js");

  // Tabs
  var tabs = document.querySelectorAll(".tab"), panels = document.querySelectorAll(".panel");
  function show(id) {{
    panels.forEach(function (p) {{ p.hidden = p.id !== id; }});
    tabs.forEach(function (t) {{ t.setAttribute("aria-selected", t.dataset.tab === id); }});
  }}
  tabs.forEach(function (t) {{
    t.addEventListener("click", function (ev) {{
      ev.preventDefault(); show(t.dataset.tab);
      try {{ history.replaceState(null, "", "#" + t.dataset.tab); }} catch (e) {{}}
    }});
  }});
  var fromHash = location.hash.slice(1);
  show(document.getElementById(fromHash) && document.getElementById(fromHash).classList.contains("panel") ? fromHash : "tasks");

  // Attendance: pick a class, draw its monthly bar chart
  var att = JSON.parse(document.getElementById("att-data").textContent);
  var pick = document.getElementById("att-pick"), barsEl = document.getElementById("att-bars"),
      titleEl = document.getElementById("att-title"), sumEl = document.getElementById("att-sum");
  var byId = {{}};
  att.series.forEach(function (s) {{ byId[s.id] = s; }});
  function esc(t) {{ var d = document.createElement("div"); d.textContent = t; return d.innerHTML; }}
  function draw(id) {{
    var s = byId[id] || att.series[0];
    var vals = s.v.filter(function (v) {{ return v !== null; }});
    var top = Math.max.apply(null, vals.concat([1]));
    titleEl.textContent = s.label;
    barsEl.setAttribute("aria-label", s.label + ": ממוצע משתתפות לפי חודש");
    barsEl.innerHTML = att.months.map(function (m, i) {{
      var v = s.v[i], partial = i === att.partial, label = m + (partial ? "*" : "");
      if (v === null) {{
        return '<div class="bar-col" title="' + esc(att.monthsFull[i] + ": השיעור לא התקיים") + '"><div class="bar-track">' +
          '<span class="bar-none">–</span></div><span class="bar-x">' + label + '</span></div>';
      }}
      var tip = att.monthsFull[i] + ": " + v.toFixed(1) + " משתתפות בממוצע, " + s.n[i] + " שיעורים";
      return '<div class="bar-col" title="' + esc(tip) + '"><div class="bar-track">' +
        '<div class="bar' + (partial ? " partial" : "") + '" style="height:' + (v / top * 100).toFixed(1) + '%">' +
        '<span class="bar-v">' + v.toFixed(1) + '</span></div></div><span class="bar-x">' + label + '</span></div>';
    }}).join("");
    // Summary over complete months: overall average (weighted by classes held), best and worst month.
    var tot = 0, cnt = 0, best = -1, worst = -1;
    s.v.forEach(function (v, i) {{
      if (v === null || i === att.partial) return;
      tot += v * s.n[i]; cnt += s.n[i];
      if (best < 0 || v > s.v[best]) best = i;
      if (worst < 0 || v < s.v[worst]) worst = i;
    }});
    sumEl.innerHTML = cnt ? "ממוצע לאורך התקופה: <b>" + (tot / cnt).toFixed(1) + "</b> · החודש הכי חזק: " +
      esc(att.monthsFull[best]) + " (<b>" + s.v[best].toFixed(1) + "</b>) · הכי חלש: " +
      esc(att.monthsFull[worst]) + " (<b>" + s.v[worst].toFixed(1) + "</b>)" : "";
  }}
  pick.addEventListener("change", function () {{ draw(pick.value); }});
  draw(pick.value);

  // Joining & leaving: open a month's names from the table or a tile
  var jl = document.getElementById("joinleave");
  function openNames(month, group) {{
    var target = null;
    jl.querySelectorAll(".jl-names").forEach(function (n) {{
      var on = n.dataset.month === month; n.classList.toggle("open", on); if (on) target = n;
    }});
    jl.querySelectorAll("tr[data-open]").forEach(function (tr) {{ tr.setAttribute("aria-pressed", tr.dataset.open === month); }});
    if (!target) return;
    var g = group && target.querySelector('[data-group="' + group + '"]');
    if (g) g.open = true;
    (g || target).scrollIntoView({{ behavior: "smooth", block: "start" }});
  }}
  jl.querySelectorAll("[data-open]").forEach(function (el) {{
    el.addEventListener("click", function () {{ openNames(el.dataset.open, el.dataset.group); }});
    el.addEventListener("keydown", function (ev) {{
      if (ev.key === "Enter" || ev.key === " ") {{ ev.preventDefault(); openNames(el.dataset.open, el.dataset.group); }}
    }});
  }});
  jl.querySelectorAll(".jl-close").forEach(function (b) {{
    b.addEventListener("click", function () {{
      openNames(null);
      jl.querySelector(".jl-table").scrollIntoView({{ behavior: "smooth", block: "start" }});
    }});
  }});

  // Editable WhatsApp messages (one per tab)
  function updateLinks(kind, text) {{
    document.querySelectorAll('a[data-wa][data-kind="' + kind + '"]').forEach(function (a) {{
      var first = a.closest(".card").dataset.first;
      a.href = "https://wa.me/" + a.dataset.wa + "?text=" + encodeURIComponent(text.split("{{שם}}").join(first));
    }});
  }}
  document.querySelectorAll("textarea.msg").forEach(function (ta) {{
    var key = "studio-dashboard-msg-" + ta.dataset.kind;
    try {{ var saved = localStorage.getItem(key); if (saved) ta.value = saved; }} catch (e) {{}}
    ta.addEventListener("input", function () {{
      try {{ localStorage.setItem(key, ta.value); }} catch (e) {{}}
      updateLinks(ta.dataset.kind, ta.value || ta.dataset.default);
    }});
    updateLinks(ta.dataset.kind, ta.value || ta.dataset.default);
  }});

  // Absence filters
  var absence = document.getElementById("absence");
  var q = absence.querySelector(".q"), active = {{}};
  function apply() {{
    var term = q.value.trim();
    var filtering = term || Object.keys(active).some(function (k) {{ return active[k]; }});
    absence.querySelectorAll(".bucket").forEach(function (b) {{
      var shown = 0;
      b.querySelectorAll(".card").forEach(function (c) {{
        var d = c.dataset, ok = true;
        if (term && d.name.indexOf(term) === -1) ok = false;
        if (active.trial && d.trial !== "1") ok = false;
        if (active.debt && d.debt !== "1") ok = false;
        if (active.nofuture && d.future === "1") ok = false;
        if (active.regular && +d.visits < 4) ok = false;
        c.classList.toggle("hidden", !ok);
        if (ok) shown++;
      }});
      var cnt = b.querySelector(".count");
      cnt.textContent = filtering ? shown + " מתוך " + cnt.dataset.total : cnt.dataset.total;
      if (filtering && shown) b.open = true;
    }});
  }}
  absence.querySelectorAll(".chip").forEach(function (c) {{
    c.addEventListener("click", function () {{
      var on = c.getAttribute("aria-pressed") !== "true";
      c.setAttribute("aria-pressed", on);
      active[c.dataset.filter] = on;
      apply();
    }});
  }});
  q.addEventListener("input", apply);

  // Birthday month picker: show one month at a time
  var months = document.querySelectorAll(".bmonth"), monthChips = document.querySelectorAll(".month-chip");
  function pickMonth(m) {{
    months.forEach(function (d) {{ var on = d.dataset.month === m; d.classList.toggle("hidden", !on); if (on) d.open = true; }});
    monthChips.forEach(function (c) {{ c.setAttribute("aria-pressed", c.dataset.month === m); }});
  }}
  monthChips.forEach(function (c) {{ c.addEventListener("click", function () {{ pickMonth(c.dataset.month); }}); }});
  if (monthChips.length) pickMonth(monthChips[0].dataset.month);
}})();
</script>
</body>
</html>
"""


def held_classes(arbox: ArboxClient, today: date) -> tuple[list[dict], list[dict]]:
    """Every class held since MONTHLY_FROM, and the bookings of the last 30 days (or more).

    Finished months come from the saved history. Only the last 30 days are downloaded, plus any
    finished month that isn't saved yet (all of them on the first run, one at each month's end).
    """
    finished = attendance_history.finished_months(MONTHLY_FROM, today)
    saved = attendance_history.load(arbox.api_key)
    missing = [m for m in finished if m not in saved]
    start = today - timedelta(days=30)  # 30 days are needed for the absence tab
    if missing:
        start = min(start, date.fromisoformat(f"{missing[0]}-01"))
    bookings = fetch_bookings(arbox, start, today)
    fresh = merge_sessions(arbox.schedule(start, today), bookings, today)

    for month in missing:
        saved[month] = [c for c in fresh if f"{c['date']:%Y-%m}" == month]
    if missing:
        attendance_history.save({m: saved[m] for m in finished}, arbox.api_key)
    print(f"Attendance: {len(finished) - len(missing)} finished months from history, {len(missing)} downloaded")
    this_month = [c for c in fresh if c["date"] >= today.replace(day=1)]
    return [c for m in finished for c in saved[m]] + this_month, bookings


def client_directory(memberships: list[dict], active: list[dict]) -> list[dict]:
    """Name and phone per client, from data already downloaded (the full users list is 13 more requests)."""
    people = {m["user_id"]: {k: m.get(k) for k in ("user_id", "full_name", "phone")} for m in memberships}
    for a in active:  # memberships have no separate first name; for former clients it's the name's first word
        person = people.setdefault(a["user_id"], {k: a.get(k) for k in ("user_id", "full_name", "phone")})
        person["first_name"] = a.get("first_name")
    return list(people.values())


def build(arbox: ArboxClient, today: date, memberships: list[dict], types: dict, tasks: list[dict]) -> None:
    """Writes output/dashboard.html. Prints counts only, no client details."""
    classes, bookings = held_classes(arbox, today)
    members, active, location, came_today = collect(arbox, today, bookings, memberships)
    users = client_directory(memberships, active)
    first, last = today - timedelta(days=TASKS_LOOKBACK_DAYS), today + timedelta(days=TASKS_AHEAD_DAYS)
    shown = [t for t in tasks if first.isoformat() <= t["reminder_time"][:10] <= last.isoformat()]
    joins = join_leave(memberships, types, users, today)
    monthly = monthly_attendance(classes, today)

    out = Path("output")
    out.mkdir(exist_ok=True)
    path = out / "dashboard.html"
    path.write_text(render(members, active, monthly, open_tasks(shown, users, today), joins, location, today,
                           datetime.now()), encoding="utf-8")
    print(f"{len(members)} members not seen today, {came_today} came today, "
          f"{len(monthly['types'])} class types / {len(monthly['slots'])} recurring classes -> {path}")


def main() -> None:
    today = date.today()
    arbox = ArboxClient()
    types = {t["membership_type_id"]: t for t in arbox.membership_types()}
    tasks = arbox.tasks(today - timedelta(days=TASKS_LOOKBACK_DAYS), today + timedelta(days=TASKS_AHEAD_DAYS))
    build(arbox, today, arbox.user_memberships(), types, tasks)
    print(f"Arbox requests in this run: {arbox.requests_made}")


if __name__ == "__main__":
    main()
