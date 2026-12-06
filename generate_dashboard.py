"""Builds output/dashboard.html: a single self-contained studio dashboard to send to the studio.

Two tabs: who hasn't come (absence by time buckets) and client birthdays by month.
All data is embedded in the file (no API key, no server). The page is pre-rendered HTML, so it
still shows the data where JavaScript doesn't run (e.g. some phone file previews); tabs, filters,
search and the editable WhatsApp messages work when it's opened in a normal browser.

Usage:  python generate_dashboard.py
"""
from __future__ import annotations

import html
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from arbox_client import ArboxClient

ABSENCE_MESSAGE = "היי {שם}, מתגעגעות אלייך בסטודיו 🙂 נשמח לראות אותך בשיעור השבוע!"
BIRTHDAY_MESSAGE = "מזל טוב {שם}! 🎂 מאחלות לך שנה מלאה בבריאות, כוח ושמחה. מחכות לך בסטודיו 💪"

# (key, title, min_days, max_days, open_by_default)
BUCKETS = [
    ("never", "רשומות אבל עוד לא הגיעו", None, None, True),
    ("month", "לא הגיעו מעל חודש", 31, 10**6, True),
    ("weeks", "לא הגיעו 2–4 שבועות", 15, 30, True),
    ("week", "הפסיקו להגיע בשבוע האחרון", 7, 14, True),
]  # members absent fewer days than the smallest bucket aren't shown

# Class attendance report
LOOKBACK_DAYS = 90      # "last 3 months"
LOW_AVG = 6             # flag classes averaging fewer participants than this
MIN_SESSIONS = 4        # a time slot needs at least this many sessions to count as a recurring class
ACTIVE_WITHIN_DAYS = 14  # and must have run within this many days (still on the schedule)
HEBREW_DAYS = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]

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


def collect(arbox: ArboxClient, today: date, bookings: list[dict]) -> tuple[list[dict], list[dict], str, int]:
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

    members = []
    came_today = 0
    for m in active:
        uid = m["user_id"]
        a = absent.get(uid)
        if a is None:
            came_today += 1
            continue
        last = (a.get("last_seen") or "")[:10] or None
        membership = a.get("membership_name") or (latest_booking.get(uid) or {}).get("membership_type_name") or ""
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


def class_attendance(sessions: list[dict], bookings: list[dict], today: date) -> list[dict]:
    """Average participants per recurring class (same weekday + start time + class) over LOOKBACK_DAYS.

    Participants = bookings. Check-in isn't marked consistently at the studio, so it isn't used.
    Sessions with nobody booked count as 0.
    """
    booked: dict[tuple, int] = {}
    for b in bookings:
        k = (b["date"], b["time"][:5], clean(b["class_name"]))
        booked[k] = booked.get(k, 0) + 1

    slots: dict[tuple, list[dict]] = {}
    for s in sessions:
        d = date.fromisoformat(s["date"])
        if d > today:
            continue
        start = s["start_time"][:5]
        weekday = (d.weekday() + 1) % 7  # 0 = Sunday
        slots.setdefault((weekday, start, class_name(s["session_name"])), []).append({
            "date": d,
            "count": booked.get((s["date"], start, clean(s["session_name"])), 0),
            "cap": s.get("max_participants") or 0,
            "coach": ((s.get("staff_member") or {}).get("name") or "").strip(),
        })

    rows = []
    for (weekday, start, name), runs in slots.items():
        last = max(r["date"] for r in runs)
        if len(runs) < MIN_SESSIONS or (today - last).days > ACTIVE_WITHIN_DAYS:
            continue
        avg = sum(r["count"] for r in runs) / len(runs)
        recent = [r["count"] for r in runs if (today - r["date"]).days < 28]
        cap = max(r["cap"] for r in runs)
        coaches = [r["coach"] for r in sorted(runs, key=lambda r: r["date"]) if r["coach"]]
        rows.append({
            "weekday": weekday, "start": start, "name": name,
            "sessions": len(runs), "avg": avg,
            "recent_avg": sum(recent) / len(recent) if recent else None,
            "cap": cap, "fill": avg / cap if cap else None,
            "coach": coaches[-1] if coaches else "",
            "zoom": "zoom" in name.lower(),
        })
    rows.sort(key=lambda r: (r["avg"], r["weekday"], r["start"]))
    return rows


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

def render_class_card(c: dict) -> str:
    e = html.escape
    low = c["avg"] < LOW_AVG
    level = "crit" if c["avg"] < LOW_AVG / 2 else ("low" if low else "fine")
    badges = []
    if c["recent_avg"] is not None:
        diff = c["recent_avg"] - c["avg"]
        trend = "up" if diff >= 0.5 else ("down" if diff <= -0.5 else "flat")
        arrow = {"up": "↑", "down": "↓", "flat": "→"}[trend]
        badges.append(f'<span class="badge trend-{trend}">4 שבועות אחרונים: {c["recent_avg"]:.1f} {arrow}</span>')
    fill = f' · תפוסה {c["fill"]:.0%} מתוך {c["cap"]} מקומות' if c["fill"] is not None else ""
    coach = f' · {e(c["coach"])}' if c["coach"] else ""
    return f"""
      <li class="card slot {level}{'' if low else ' above'}">
        <div class="days"><span class="days-num">{c['avg']:.1f}</span><span class="days-label">בממוצע</span></div>
        <div class="info">
          <div class="name">{e(c['name'])}</div>
          <div class="meta">יום {HEBREW_DAYS[c['weekday']]} {c['start']}{coach}</div>
          <div class="meta">{c['sessions']} שיעורים ב־3 החודשים האחרונים{fill}</div>
          {badges_html(badges)}
        </div>
      </li>"""


def render_attendance(rows: list[dict]) -> str:
    studio = [r for r in rows if not r["zoom"]]
    zoom = [r for r in rows if r["zoom"]]
    low_studio = sum(1 for r in studio if r["avg"] < LOW_AVG)
    low_zoom = sum(1 for r in zoom if r["avg"] < LOW_AVG)

    def section(key: str, title: str, items: list[dict], n_low: int, note: str = "") -> str:
        cards = "".join(render_class_card(r) for r in items) or '<li class="empty">אין שיעורים כאן</li>'
        return f"""
    <details class="bucket classes" id="c-{key}" open>
      <summary><span class="dot"></span><h2>{title}</h2><span class="count" data-low="{n_low}" data-all="{len(items)}">{n_low}</span></summary>
      {f'<p class="hint section-note">{note}</p>' if note else ''}
      <ul class="list">{cards}</ul>
    </details>"""

    return f"""
  <section class="panel" id="attendance" aria-label="ממוצע הגעה לשיעורים">
    <div class="bday-head">
      <h2 class="panel-title">שיעורים עם ממוצע הגעה נמוך</h2>
      <p class="hint">שיעורים קבועים שממוצע המשתתפות בהם ב־3 החודשים האחרונים הוא פחות מ־{LOW_AVG}.
        שיעור קבוע = אותו שיעור באותו יום ושעה, לפחות {MIN_SESSIONS} פעמים ב־3 חודשים, ועדיין במערכת.
        הספירה לפי הרשמות (צ'ק־אין לא מסומן בעקביות).</p>
    </div>
    <div class="tools" data-panel="attendance">
      <div class="chips"><button class="chip" id="show-all-classes" aria-pressed="false">הצגת כל השיעורים ({len(rows)})</button></div>
    </div>
    {section('studio', 'שיעורים בסטודיו', studio, low_studio)}
    {section('zoom', 'שיעורי זום', zoom, low_zoom,
             'בזום כמעט אין הרשמות דרך Arbox, כך שייתכן שהמספרים לא משקפים את ההשתתפות בפועל.')}
  </section>"""


# --- page -----------------------------------------------------------------------

def render(members: list[dict], active: list[dict], classes: list[dict], location: str,
           today: date, generated: datetime) -> str:
    bdays = birthdays(active, today)
    this_month = sum(1 for b in bdays if b["month"] == today.month)
    return TEMPLATE.format(
        low_classes=sum(1 for c in classes if c["avg"] < LOW_AVG),
        attendance=render_attendance(classes),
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
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #151412; --surface: #1f1d1b; --ink: #f2efeb; --ink-2: #a8a19a; --line: #2f2c29;
      --never: #a78bfa; --month: #f87171; --weeks: #fbbf24; --week: #22d3ee; --recent: #a8a29e; --ok: #4ade80;
      --bday: #f472b6; --wa: #25d366; --chip: #2a2724; --shadow: none;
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
  .classes {{ --c: var(--weeks); }}
  .slot.crit {{ --c: var(--month); }} .slot.low {{ --c: var(--weeks); }} .slot.fine {{ --c: var(--ok); }}
  .slot.above {{ display: none; }}
  .show-all .slot.above {{ display: grid; }}
  .section-note {{ margin: -4px 4px 8px; }}
  .badge.trend-up {{ background: color-mix(in srgb, var(--ok) 15%, transparent); color: var(--ok); }}
  .badge.trend-down {{ background: color-mix(in srgb, var(--month) 15%, transparent); color: var(--month); }}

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
    <a class="tab" role="tab" href="#absence" data-tab="absence" aria-selected="true">מי לא הגיעה <span class="n">({absent_week})</span></a>
    <a class="tab" role="tab" href="#birthdays" data-tab="birthdays" aria-selected="false">ימי הולדת <span class="n">({bday_month} החודש)</span></a>
    <a class="tab" role="tab" href="#attendance" data-tab="attendance" aria-selected="false">ממוצע הגעה <span class="n">({low_classes})</span></a>
  </nav>

  {absence}
  {birthdays}
  {attendance}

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
  show(document.getElementById(fromHash) && document.getElementById(fromHash).classList.contains("panel") ? fromHash : "absence");

  // Class attendance: show only low classes, or all of them
  var allBtn = document.getElementById("show-all-classes");
  if (allBtn) allBtn.addEventListener("click", function () {{
    var on = allBtn.getAttribute("aria-pressed") !== "true";
    allBtn.setAttribute("aria-pressed", on);
    var panel = document.getElementById("attendance");
    panel.classList.toggle("show-all", on);
    panel.querySelectorAll(".count[data-low]").forEach(function (c) {{ c.textContent = on ? c.dataset.all : c.dataset.low; }});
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


def main() -> None:
    today = date.today()
    arbox = ArboxClient()
    start = today - timedelta(days=LOOKBACK_DAYS)
    bookings = fetch_bookings(arbox, start, today)
    sessions = arbox.schedule(start, today)

    members, active, location, came_today = collect(arbox, today, bookings)
    classes = class_attendance(sessions, bookings, today)

    out = Path("output")
    out.mkdir(exist_ok=True)
    path = out / "dashboard.html"
    path.write_text(render(members, active, classes, location, today, datetime.now()), encoding="utf-8")
    low = sum(1 for c in classes if c["avg"] < LOW_AVG)
    print(f"{len(members)} members not seen today, {came_today} came today, "
          f"{low}/{len(classes)} recurring classes average < {LOW_AVG} -> {path.resolve()}")


if __name__ == "__main__":
    main()
