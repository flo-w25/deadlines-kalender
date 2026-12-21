import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup
from icalendar import Alarm, Calendar, Event
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "sources.yaml"
STATE_FILE = ROOT / "state.json"
EVENTS_FILE = ROOT / "events.json"
ICS_FILE = ROOT / "docs" / "kalender.ics"

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
BERLIN_TZ = ZoneInfo("Europe/Berlin")
MAX_API_CALLS_PER_RUN = int(os.environ.get("MAX_API_CALLS", "25"))
SLEEP_BETWEEN_CALLS = 3.2
API_TIMEOUT_SECONDS = 45
FORCE_REFRESH = os.environ.get("FORCE_REFRESH", "").lower() in {"1", "true", "yes"}

USER_AGENT = (
    "Mozilla/5.0 (compatible; IS-Deadlines-CalendarBot/1.0; "
    "+https://github.com/)"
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


def log(msg: str) -> None:
    print(msg, flush=True)


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def save_json(path: Path, data) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def fetch_page_text(url: str, max_chars: int) -> str:
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    content_type = resp.headers.get("Content-Type", "").lower()

    if "pdf" in content_type or url.lower().endswith(".pdf"):
        reader = PdfReader(io.BytesIO(resp.content))
        parts = [(p.extract_text() or "") for p in reader.pages]
        text = "\n".join(parts)
    else:
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
            tag.decompose()
        text = soup.get_text("\n", strip=True)

    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    return cleaned[:max_chars]


def extract_json_payload(raw_text: str):
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    match = re.search(r"(\{.*\}|\[.*\])", cleaned, flags=re.DOTALL)
    if not match:
        raise ValueError(f"Kein JSON in Modellantwort gefunden: {cleaned[:200]}")
    return json.loads(match.group(1))


def call_openrouter(source: dict, text: str, api_key: str, model: str) -> tuple[list[dict], str]:
    today_str = date.today().isoformat()
    notes = source.get("notes", "")
    system_prompt = (
        "Du extrahierst akademische Termine, Konferenzdaten, Paper-Deadlines und "
        "Universitätstermine als striktes JSON. Antworte ausschließlich mit gültigem JSON "
        "ohne Markdown oder Erklärtext."
    )
    user_prompt = f"""Heute ist {today_str}.
Quelle: {source['name']} ({source['url']})
Kategorie: {source.get('category', 'Termin')}
Zusatzhinweis: {notes or 'keine'}

Extrahiere alle relevanten zukünftigen und kürzlich vergangenen Termine (ab 90 Tagen vor heute).
Wichtig:
- Verwende bei Deadlines als start_date das OFFIZIELLE Datum aus der Quelle (z.B. AoE-Datum beibehalten).
- Wenn eine Uhrzeit und Zeitzone angegeben ist (z.B. AoE, HST, MEZ, MESZ, CET, CEST, UTC), trage sie separat in deadline_time (HH:MM, 24h) und timezone ein.
- Wenn bei jährlichen Seiten (wie HICSS) kein Jahr steht, leite das nächste plausible Jahr relativ zu heute ({today_str}) ab.
- Erfinde keine Termine, die nicht im Text stehen.
- Titel kurz und klar auf Deutsch oder im Fachbegriff (inkl. Konferenz-/Uni-Kürzel, z.B. "WI 2027: Full Paper Deadline" oder "Uni Bamberg: Vorlesungszeit SoSe 2027").

Rückgabeformat (exakt dieses JSON-Objekt):
{{
  "events": [
    {{
      "title": "string",
      "start_date": "YYYY-MM-DD",
      "end_date": "YYYY-MM-DD",
      "deadline_time": "HH:MM or null",
      "timezone": "AoE/HST/MEZ/MESZ/CET/CEST/UTC/EST/PST or null",
      "description": "kurze Zusatzinfo (Ort, Track, Hinweis)",
      "is_deadline": true
    }}
  ]
}}

Seitentext:
---
{text}
---"""

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": "IS Deadlines & Uni Bamberg Kalender",
    }
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 3000,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    resp = requests.post(
        OPENROUTER_URL,
        headers=headers,
        json=payload,
        timeout=API_TIMEOUT_SECONDS,
    )
    if resp.status_code in {401, 403}:
        log(f"  [FEHLER] OpenRouter HTTP {resp.status_code} (Key/Berechtigung prüfen): {resp.text[:300]}")
        sys.exit(1)
    if not resp.ok:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")

    data = resp.json()
    used_model = data.get("model", model)
    choices = data.get("choices") or []
    if not choices:
        raise ValueError(f"Keine choices in OpenRouter-Antwort: {str(data)[:250]}")
    content = choices[0].get("message", {}).get("content")
    if not content or not isinstance(content, str):
        raise ValueError("Leere Antwort von OpenRouter")

    parsed = extract_json_payload(content)
    if isinstance(parsed, list):
        return parsed, used_model
    if isinstance(parsed, dict) and isinstance(parsed.get("events"), list):
        return parsed["events"], used_model
    raise ValueError("Unerwartete JSON-Struktur von OpenRouter")


def parse_iso_date(val) -> date | None:
    if not isinstance(val, str):
        return None
    try:
        return date.fromisoformat(val.strip()[:10])
    except ValueError:
        return None


def format_title_with_german_time(
    title: str,
    start_d: date,
    deadline_time: str | None,
    tz_raw: str | None,
) -> str:
    if not deadline_time or not isinstance(deadline_time, str):
        return title
    m = re.match(r"^(\d{1,2}):(\d{2})$", deadline_time.strip())
    if (
        not m
        or not tz_raw
        or not isinstance(tz_raw, str)
        or tz_raw.strip().lower() in {"null", "none"}
    ):
        return title

    tz_key = tz_raw.strip().upper()
    src_tz = TIMEZONE_MAP.get(tz_key)
    if src_tz is None:
        return f"{title} ({deadline_time} {tz_raw.strip()})"

    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return title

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


def normalize_events(raw_events: list[dict], source: dict, defaults: dict) -> list[dict]:
    cutoff = date.today() - timedelta(days=90)
    reminders = source.get("reminders_days", defaults.get("reminders_days", [14, 2]))
    normalized = []
    seen_uids = set()

    for item in raw_events:
        if not isinstance(item, dict):
            continue
        raw_title = str(item.get("title", "")).strip()
        start_d = parse_iso_date(item.get("start_date"))
        if not raw_title or not start_d:
            continue

        end_d = parse_iso_date(item.get("end_date")) or start_d
        if end_d < start_d:
            end_d = start_d
        if end_d < cutoff:
            continue

        title = format_title_with_german_time(
            raw_title,
            start_d,
            item.get("deadline_time"),
            item.get("timezone"),
        )
        desc_parts = []
        raw_desc = str(item.get("description") or "").strip()
        if raw_desc:
            desc_parts.append(raw_desc)
        desc_parts.append(f"Quelle: {source['url']}")
        description = "\n".join(desc_parts)

        title_norm = re.sub(r"\s+", " ", raw_title.lower())
        uid_seed = f"{source['id']}|{title_norm}|{start_d.isoformat()}"
        uid_hash = hashlib.sha1(uid_seed.encode("utf-8")).hexdigest()[:16]
        uid = f"{uid_hash}@deadlines-kalender.local"
        if uid in seen_uids:
            continue
        seen_uids.add(uid)

        normalized.append(
            {
                "uid": uid,
                "source_id": source["id"],
                "category": source.get("category", "Termin"),
                "title": title,
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "description": description,
                "url": source["url"],
                "reminders_days": reminders,
            }
        )

    return normalized


def build_ics(events: list[dict]) -> bytes:
    cal = Calendar()
    cal.add("prodid", "-//Deadlines Kalender//IS & Uni Bamberg//DE")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("x-wr-calname", "IS-Konferenzen & Uni Bamberg")
    cal.add("x-wr-timezone", "Europe/Berlin")
    cal.add("x-published-ttl", "PT6H")
    cal.add("REFRESH-INTERVAL", timedelta(hours=6), parameters={"VALUE": "DURATION"})

    stamp = datetime.now(timezone.utc)
    for ev in events:
        event = Event()
        event.add("uid", ev["uid"])
        event.add("dtstamp", stamp)
        start_d = date.fromisoformat(ev["start_date"])
        end_d = date.fromisoformat(ev["end_date"])
        event.add("dtstart", start_d)
        event.add("dtend", end_d + timedelta(days=1))
        event.add("summary", ev["title"])
        event.add("description", ev["description"])
        event.add("url", ev["url"])
        event.add("categories", [ev["category"]])
        event.add("status", "CONFIRMED")
        event.add("transp", "TRANSPARENT")
        event.add("x-microsoft-cdo-busystatus", "FREE")

        for days_before in ev.get("reminders_days", []):
            if isinstance(days_before, int) and days_before >= 0:
                alarm = Alarm()
                alarm.add("action", "DISPLAY")
                alarm.add("description", f"Erinnerung: {ev['title']}")
                alarm.add("trigger", timedelta(days=-days_before))
                event.add_component(alarm)

        cal.add_component(event)

    return cal.to_ical()


def main() -> None:
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    model = os.environ.get("OPENROUTER_MODEL", "openrouter/free").strip() or "openrouter/free"

    config = yaml.safe_load(SOURCES_FILE.read_text(encoding="utf-8"))
    defaults = config.get("defaults", {})
    sources = config.get("sources", [])
    state = load_json(STATE_FILE, {})
    prev_events = load_json(EVENTS_FILE, [])

    log(f"Start: {len(sources)} Quellen | Modell: {model} | FORCE_REFRESH={FORCE_REFRESH}")

    all_events: list[dict] = []
    calls_used = 0
    stop_api = False

    for idx, src in enumerate(sources, start=1):
        sid = src["id"]
        url = src["url"]
        max_chars = src.get("max_chars_per_page", defaults.get("max_chars_per_page", 24000))
        cached = state.get(sid, {})
        cached_events = cached.get("events", [])
        cached_hash = cached.get("hash")

        log(f"[{idx}/{len(sources)}] Prüfe {sid}: {url}")
        try:
            text = fetch_page_text(url, max_chars=max_chars)
        except Exception as exc:
            log(f"  [WARN] Abruf fehlgeschlagen ({exc}) – behalte Cache ({len(cached_events)} Termine).")
            all_events.extend(cached_events)
            continue

        if len(text) < 80:
            log(f"  [WARN] Kaum Text gefunden ({len(text)} Zeichen) – behalte Cache.")
            all_events.extend(cached_events)
            continue

        page_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if not FORCE_REFRESH and page_hash == cached_hash and cached_events is not None:
            log(f"  [OK] Unverändert (Hash gleich) – {len(cached_events)} Termine übernommen.")
            all_events.extend(cached_events)
            continue

        if not api_key:
            log("  [FEHLER] OPENROUTER_API_KEY fehlt – kann geänderte Seite nicht auswerten.")
            sys.exit(1)

        if stop_api or calls_used >= MAX_API_CALLS_PER_RUN:
            log(f"  [WARN] API-Aufrufe gestoppt (Limit/429) – behalte Cache ({len(cached_events)} Termine).")
            all_events.extend(cached_events)
            continue

        new_events = None
        for attempt in range(2):
            try:
                if calls_used > 0:
                    time.sleep(SLEEP_BETWEEN_CALLS)
                calls_used += 1
                t0 = time.monotonic()
                log(f"  -> OpenRouter-Call #{calls_used} (Versuch {attempt + 1}, {len(text)} Zeichen)...")
                raw, used_model = call_openrouter(src, text, api_key, model)
                elapsed = time.monotonic() - t0
                new_events = normalize_events(raw, src, defaults)
                log(f"  [OK] Modell={used_model} in {elapsed:.1f}s -> {len(new_events)} Termine")
                break
            except Exception as exc:
                err_str = str(exc)
                log(f"  [WARN] Versuch {attempt + 1} fehlgeschlagen: {err_str}")
                if "HTTP 429" in err_str:
                    if attempt == 0:
                        log("  -> Rate-Limit erkannt, warte 10s...")
                        time.sleep(10)
                    else:
                        log("  -> Weiterhin HTTP 429 – überspringe weitere API-Calls für diesen Lauf.")
                        stop_api = True
                else:
                    time.sleep(3)

        if new_events is None:
            log(f"  [WARN] Extraktion fehlgeschlagen – behalte Cache ({len(cached_events)} Termine).")
            all_events.extend(cached_events)
            continue

        if len(new_events) == 0 and len(cached_events) >= 2:
            log(f"  [WARN] Plötzlich 0 Termine (vorher {len(cached_events)}) – Schutz aktiv, behalte Cache.")
            all_events.extend(cached_events)
            continue

        state[sid] = {
            "hash": page_hash,
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "events": new_events,
        }
        all_events.extend(new_events)

    all_events.sort(key=lambda e: (e["start_date"], e["title"].lower()))
    save_json(STATE_FILE, state)

    ICS_FILE.parent.mkdir(parents=True, exist_ok=True)
    if all_events != prev_events or not ICS_FILE.exists():
        save_json(EVENTS_FILE, all_events)
        ICS_FILE.write_bytes(build_ics(all_events))
        log(f"Aktualisiert: {len(all_events)} Termine -> docs/kalender.ics (API-Calls: {calls_used})")
    else:
        log(f"Keine Terminänderung nötig ({len(all_events)} Termine, API-Calls: {calls_used}).")


if __name__ == "__main__":
    main()
