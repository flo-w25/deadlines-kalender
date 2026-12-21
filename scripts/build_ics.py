import hashlib
import html
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from icalendar import Alarm, Calendar, Event

ROOT = Path(__file__).resolve().parent.parent
INPUT_FILE = ROOT / "termine.yaml"
OUT_DIR = ROOT / "docs"
ICS_FILE = OUT_DIR / "kalender.ics"
INDEX_FILE = OUT_DIR / "index.html"

BERLIN_TZ = ZoneInfo("Europe/Berlin")
DEFAULT_FEED_URL = os.environ.get(
    "FEED_URL",
    "https://flo-w25.github.io/deadlines-kalender/kalender.ics",
)

TIMEZONE_MAP = {
    "AOE": timezone(timedelta(hours=-12)),
    "UTC": timezone.utc,
    "GMT": timezone.utc,
    "HST": ZoneInfo("Pacific/Honolulu"),
    "CET": timezone(timedelta(hours=1)),
    "MEZ": timezone(timedelta(hours=1)),
    "CEST": timezone(timedelta(hours=2)),
    "MESZ": timezone(timedelta(hours=2)),
    "EUROPE/BERLIN": BERLIN_TZ,
    "EST": timezone(timedelta(hours=-5)),
    "EDT": timezone(timedelta(hours=-4)),
    "ET": ZoneInfo("America/New_York"),
    "PST": timezone(timedelta(hours=-8)),
    "PDT": timezone(timedelta(hours=-7)),
    "PT": ZoneInfo("America/Los_Angeles"),
    "CST": timezone(timedelta(hours=-6)),
    "CDT": timezone(timedelta(hours=-5)),
}


def parse_date(val, field_name: str, title: str) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        try:
            return date.fromisoformat(val.strip()[:10])
        except ValueError as exc:
            raise ValueError(
                f"Ungültiges Datum '{val}' in '{field_name}' bei '{title}' (erwartet YYYY-MM-DD)."
            ) from exc
    raise ValueError(f"Datum fehlt oder ist ungültig in '{field_name}' bei '{title}'.")


def parse_time_str(val) -> str | None:
    if val is None:
        return None
    if isinstance(val, int) and 0 <= val < 1440:
        # Fängt unquotierte YAML-1.1-Uhrzeiten (z.B. 23:59 -> 1439) ab
        hh, mm = divmod(val, 60)
        return f"{hh:02d}:{mm:02d}"
    s = str(val).strip()
    if not s or s.lower() in {"null", "none"}:
        return None
    return s


def format_title(title: str, start_d: date, deadline_time: str | None, tz_raw: str | None) -> str:
    if not deadline_time:
        return title
    m = re.match(r"^(\d{1,2}):(\d{2})$", deadline_time)
    if not m:
        raise ValueError(
            f"Ungültige Uhrzeit '{deadline_time}' bei '{title}' (erwartet HH:MM, z.B. \"23:59\")."
        )
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Uhrzeit außerhalb 00:00-23:59 bei '{title}': '{deadline_time}'.")

    if not tz_raw or str(tz_raw).strip().lower() in {"null", "none", ""}:
        return f"{title} (bis {hh:02d}:{mm:02d})"

    tz_key = str(tz_raw).strip().upper()
    src_tz = TIMEZONE_MAP.get(tz_key)
    if src_tz is None:
        return f"{title} (bis {hh:02d}:{mm:02d} {str(tz_raw).strip()})"

    src_dt = datetime(start_d.year, start_d.month, start_d.day, hh, mm, tzinfo=src_tz)
    berlin_dt = src_dt.astimezone(BERLIN_TZ)
    offset = berlin_dt.utcoffset()
    if offset == timedelta(hours=1):
        de_tz = "MEZ"
    elif offset == timedelta(hours=2):
        de_tz = "MESZ"
    else:
        de_tz = berlin_dt.tzname() or "CET"

    if berlin_dt.date() != start_d:
        hint = f"bis {berlin_dt.strftime('%d.%m. %H:%M')} {de_tz}"
    else:
        hint = f"bis {berlin_dt.strftime('%H:%M')} {de_tz}"

    if tz_key == "AOE":
        hint += f" · AoE {hh:02d}:{mm:02d}"
    elif tz_key not in {"MEZ", "MESZ", "CET", "CEST", "EUROPE/BERLIN"}:
        hint += f" · {tz_key} {hh:02d}:{mm:02d}"

    if re.search(rf"\b{re.escape(de_tz)}\b", title):
        return title
    return f"{title} ({hint})"


def load_events(config: dict) -> list[dict]:
    cal_cfg = config.get("calendar") or {}
    default_reminders = cal_cfg.get("default_reminders_days", [14, 2])
    raw_items = config.get("events") or []

    events: list[dict] = []
    seen_uids: set[str] = set()

    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            continue
        raw_title = str(item.get("title") or "").strip()
        if not raw_title:
            raise ValueError(f"Eintrag #{idx} hat keinen 'title'.")

        start_d = parse_date(item.get("start_date"), "start_date", raw_title)
        end_d = (
            parse_date(item["end_date"], "end_date", raw_title)
            if item.get("end_date") is not None
            else start_d
        )
        if end_d < start_d:
            raise ValueError(
                f"end_date ({end_d}) liegt vor start_date ({start_d}) bei '{raw_title}'."
            )

        deadline_time = parse_time_str(item.get("deadline_time"))
        title = format_title(raw_title, start_d, deadline_time, item.get("timezone"))
        category = str(item.get("category") or "Termin").strip()
        url = str(item.get("url") or "").strip()

        desc_parts = []
        raw_desc = str(item.get("description") or "").strip()
        if raw_desc:
            desc_parts.append(raw_desc)
        if url:
            desc_parts.append(f"Quelle: {url}")
        description = "\n".join(desc_parts)

        reminders = item.get("reminders_days", default_reminders)
        custom_id = str(item.get("id") or "").strip()
        if custom_id:
            uid_seed = f"custom|{custom_id}"
        else:
            title_norm = re.sub(r"\s+", " ", raw_title.lower())
            uid_seed = f"{category.lower()}|{title_norm}|{start_d.isoformat()}"
        uid = f"{hashlib.sha1(uid_seed.encode('utf-8')).hexdigest()[:16]}@deadlines-kalender.local"
        if uid in seen_uids:
            raise ValueError(f"Doppelter Termin / doppelte UID bei '{raw_title}' ({start_d}).")
        seen_uids.add(uid)

        events.append(
            {
                "uid": uid,
                "title": title,
                "start_date": start_d,
                "end_date": end_d,
                "category": category,
                "url": url,
                "description": description,
                "reminders_days": reminders,
            }
        )

    events.sort(key=lambda e: (e["start_date"], e["title"].lower()))
    return events


def build_ics(events: list[dict], cal_name: str, cal_tz: str) -> bytes:
    cal = Calendar()
    cal.add("prodid", "-//Deadlines Kalender//IS & Uni Bamberg//DE")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("x-wr-calname", cal_name)
    cal.add("x-wr-timezone", cal_tz)
    cal.add("x-published-ttl", "PT6H")
    cal.add("REFRESH-INTERVAL", timedelta(hours=6), parameters={"VALUE": "DURATION"})

    stamp = datetime.now(timezone.utc)
    for ev in events:
        event = Event()
        event.add("uid", ev["uid"])
        event.add("dtstamp", stamp)
        event.add("dtstart", ev["start_date"])
        event.add("dtend", ev["end_date"] + timedelta(days=1))
        event.add("summary", ev["title"])
        if ev["description"]:
            event.add("description", ev["description"])
        if ev["url"]:
            event.add("url", ev["url"])
        event.add("categories", [ev["category"]])
        event.add("status", "CONFIRMED")
        event.add("transp", "TRANSPARENT")
        event.add("x-microsoft-cdo-busystatus", "FREE")

        for days_before in ev["reminders_days"]:
            if isinstance(days_before, int) and days_before >= 0:
                alarm = Alarm()
                alarm.add("action", "DISPLAY")
                alarm.add("description", f"Erinnerung: {ev['title']}")
                alarm.add("trigger", timedelta(days=-days_before))
                event.add_component(alarm)

        cal.add_component(event)

    return cal.to_ical()


def build_index_html(events: list[dict], cal_name: str, feed_url: str) -> str:
    now_str = datetime.now(BERLIN_TZ).strftime("%d.%m.%Y, %H:%M Uhr")
    rows = []
    for ev in events:
        if ev["start_date"] == ev["end_date"]:
            date_label = ev["start_date"].strftime("%d.%m.%Y")
        else:
            date_label = f"{ev['start_date'].strftime('%d.%m.%Y')} – {ev['end_date'].strftime('%d.%m.%Y')}"
        title_html = html.escape(ev["title"])
        if ev["url"]:
            title_cell = f'<a href="{html.escape(ev["url"], quote=True)}" target="_blank" rel="noopener">{title_html}</a>'
        else:
            title_cell = title_html
        cat_html = html.escape(ev["category"])
        rows.append(
            f"<tr><td>{html.escape(date_label)}</td><td>{title_cell}</td><td>{cat_html}</td></tr>"
        )

    rows_html = "\n".join(rows) if rows else '<tr><td colspan="3">Noch keine Termine eingetragen.</td></tr>'
    esc_name = html.escape(cal_name)
    esc_url = html.escape(feed_url, quote=True)

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{esc_name}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 860px; margin: 2rem auto; padding: 0 1rem; color: #1f2937; line-height: 1.5; }}
    .box {{ background: #f3f4f6; padding: 1rem; border-radius: 8px; margin: 1rem 0 2rem; }}
    code {{ word-break: break-all; font-size: 0.95rem; }}
    button {{ margin-top: 0.5rem; padding: 0.4rem 0.8rem; cursor: pointer; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 1rem; }}
    th, td {{ text-align: left; padding: 0.6rem 0.5rem; border-bottom: 1px solid #e5e7eb; }}
    th {{ background: #f9fafb; }}
    .meta {{ color: #6b7280; font-size: 0.9rem; }}
  </style>
</head>
<body>
  <h1>{esc_name}</h1>
  <p class="meta">Zuletzt erzeugt: {now_str} · {len(events)} Termine</p>
  <div class="box">
    <strong>ICS-Feed-URL zum Abonnieren in Outlook / Google / Apple Kalender:</strong><br>
    <code id="feed-url">{esc_url}</code><br>
    <button onclick="navigator.clipboard.writeText(document.getElementById('feed-url').textContent); this.textContent='Kopiert!';">URL kopieren</button>
    &nbsp; <a href="./kalender.ics">kalender.ics öffnen</a>
  </div>
  <table>
    <thead><tr><th>Datum</th><th>Termin</th><th>Kategorie</th></tr></thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>
</body>
</html>
"""


def main() -> None:
    config = yaml.safe_load(INPUT_FILE.read_text(encoding="utf-8")) or {}
    cal_cfg = config.get("calendar") or {}
    cal_name = str(cal_cfg.get("name") or "IS-Konferenzen & Uni Bamberg")
    cal_tz = str(cal_cfg.get("timezone") or "Europe/Berlin")

    events = load_events(config)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ICS_FILE.write_bytes(build_ics(events, cal_name, cal_tz))
    INDEX_FILE.write_text(build_index_html(events, cal_name, DEFAULT_FEED_URL), encoding="utf-8")
    print(f"OK: {len(events)} Termine -> docs/kalender.ics & docs/index.html")


if __name__ == "__main__":
    main()
