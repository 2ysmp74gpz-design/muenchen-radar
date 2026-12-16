"""München Event-Radar, Version 0.1

Ablauf:
  1. Seiten aus config.yaml abrufen
  2. Darin versteckte Event-Daten (schema.org / JSON-LD) auslesen
  3. Nach deinem Interessenprofil filtern
  4. Neue Events erkennen (state.json)
  5. Kalenderdatei schreiben (docs/muenchen-events.ics)
  6. Neue Events per ntfy aufs iPhone melden
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as dtparse

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state.json"
ICS_FILE = ROOT / "docs" / "muenchen-events.ics"
BERLIN = ZoneInfo("Europe/Berlin")
UTC = ZoneInfo("UTC")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; MuenchenEventRadar/0.1)"}


# ---------- Abrufen und Auslesen ----------

def fetch(url):
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return r.text


def walk(node):
    """Findet in verschachtelten JSON-Daten alle Objekte vom Typ Event."""
    if isinstance(node, list):
        for n in node:
            yield from walk(n)
    elif isinstance(node, dict):
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(isinstance(x, str) and (x.endswith("Event") or x == "Festival") for x in types):
            yield node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from walk(v)


def extract_event_nodes(html):
    soup = BeautifulSoup(html, "html.parser")
    nodes = []
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        nodes.extend(walk(data))
    return nodes


def parse_when(s):
    """Gibt (Datum oder Datum+Uhrzeit, ganztägig?) zurück oder None."""
    if not s or not isinstance(s, str):
        return None
    s = s.strip()
    all_day = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s))
    try:
        d = dtparse.parse(s)
    except (ValueError, OverflowError):
        return None
    if all_day:
        return d.date(), True
    if d.tzinfo is None:
        d = d.replace(tzinfo=BERLIN)
    return d, False


def location_text(loc):
    if isinstance(loc, list) and loc:
        loc = loc[0]
    if isinstance(loc, str):
        return loc
    if isinstance(loc, dict):
        name = loc.get("name") or ""
        addr = loc.get("address")
        if isinstance(addr, dict):
            addr = ", ".join(str(addr.get(k, "")) for k in ("streetAddress", "addressLocality") if addr.get(k))
        return ", ".join(x for x in (name, addr if isinstance(addr, str) else "") if x)
    return ""


def node_to_event(node, source_name, base_url):
    name = node.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    start = parse_when(node.get("startDate"))
    if not start:
        return None
    end = parse_when(node.get("endDate"))
    url = node.get("url") if isinstance(node.get("url"), str) else base_url
    desc = node.get("description") if isinstance(node.get("description"), str) else ""
    sval, all_day = start
    return {
        "name": re.sub(r"\s+", " ", name).strip(),
        "start": sval.isoformat(),
        "end": end[0].isoformat() if end else None,
        "all_day": all_day,
        "location": location_text(node.get("location")),
        "description": re.sub(r"\s+", " ", desc).strip()[:300],
        "url": url,
        "source": source_name,
    }


# ---------- Filtern ----------

def start_date(ev):
    s = ev["start"]
    return dt.date.fromisoformat(s[:10])


def is_relevant(ev, source_cfg, interests):
    name = ev["name"].lower()
    text = " ".join([name, ev["location"], ev["description"]]).lower()
    if any(k in name for k in interests.get("exclude_keywords", [])):
        return False
    if source_cfg.get("trust_all"):
        return True
    if any(v in text for v in interests.get("big_venues", [])):
        return True
    return any(k in text for k in interests.get("include_keywords", []))


def event_id(ev):
    key = f"{ev['name'].lower()}|{ev['start'][:10]}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


# ---------- Kalenderdatei ----------

def esc(t):
    return (t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    b = line.encode("utf-8")
    out = []
    while len(b) > 75:
        cut = 75
        while (b[cut] & 0xC0) == 0x80:
            cut -= 1
        out.append(b[:cut].decode("utf-8"))
        b = b" " + b[cut:]
    out.append(b.decode("utf-8"))
    return "\r\n".join(out)


def from_iso(s):
    if len(s) == 10:
        return dt.date.fromisoformat(s)
    return dt.datetime.fromisoformat(s)


def build_ics(events):
    now = dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "CALSCALE:GREGORIAN",
        "PRODID:-//Muenchen Radar//DE", "X-WR-CALNAME:München Events",
        "X-WR-TIMEZONE:Europe/Berlin",
    ]
    for eid, ev in sorted(events.items(), key=lambda kv: kv[1]["start"]):
        start = from_iso(ev["start"])
        end = from_iso(ev["end"]) if ev.get("end") else None
        lines += ["BEGIN:VEVENT", f"UID:{eid}@muenchen-radar", f"DTSTAMP:{now}"]
        if ev["all_day"]:
            last = end if isinstance(end, dt.date) and not isinstance(end, dt.datetime) else (end.date() if end else start)
            if last < start:
                last = start
            lines.append("DTSTART;VALUE=DATE:" + start.strftime("%Y%m%d"))
            lines.append("DTEND;VALUE=DATE:" + (last + dt.timedelta(days=1)).strftime("%Y%m%d"))
        else:
            if end is None or isinstance(end, dt.date) and not isinstance(end, dt.datetime) or end <= start:
                end = start + dt.timedelta(hours=2)
            lines.append("DTSTART:" + start.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"))
            lines.append("DTEND:" + end.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"))
        lines.append("SUMMARY:" + esc(ev["name"]))
        if ev.get("location"):
            lines.append("LOCATION:" + esc(ev["location"]))
        if ev.get("url"):
            lines.append("URL:" + ev["url"])
        lines.append("DESCRIPTION:" + esc(f"Quelle: {ev['source']}\n{ev.get('url', '')}"))
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(l) for l in lines) + "\r\n"


# ---------- Benachrichtigen ----------

def notify(message, title):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("Hinweis: NTFY_TOPIC nicht gesetzt, keine Benachrichtigung gesendet.")
        return
    try:
        r = requests.post(
            f"https://ntfy.sh/{topic}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Tags": "calendar"},
            timeout=20,
        )
        print("ntfy:", r.status_code)
    except requests.RequestException as e:
        print("ntfy-Fehler:", e)


# ---------- Hauptablauf ----------

def main():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    state = {"initialized": False, "events": {}}
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    first_run = not state.get("initialized")
    events = state["events"]

    today = dt.datetime.now(BERLIN).date()
    horizon = today + dt.timedelta(days=int(cfg.get("horizon_days", 400)))
    new_events = []

    print(f"=== Lauf am {today} (erster Lauf: {first_run}) ===")
    for src in cfg["sources"]:
        found = kept = new = 0
        try:
            html = fetch(src["url"])
            for node in extract_event_nodes(html):
                ev = node_to_event(node, src["name"], src["url"])
                if not ev:
                    continue
                found += 1
                if not (today - dt.timedelta(days=1) <= start_date(ev) <= horizon):
                    continue
                if not is_relevant(ev, src, cfg["interests"]):
                    continue
                kept += 1
                eid = event_id(ev)
                if eid not in events:
                    events[eid] = ev
                    new_events.append(ev)
                    new += 1
            print(f"{src['name']}: {found} Events gefunden, {kept} relevant, {new} neu")
        except Exception as e:  # eine kaputte Quelle darf nicht alles stoppen
            print(f"{src['name']}: FEHLER ({type(e).__name__}: {e})")

    # Vergangenes aufräumen
    for eid in list(events):
        ev = events[eid]
        last = ev["end"][:10] if ev.get("end") else ev["start"][:10]
        if dt.date.fromisoformat(last) < today - dt.timedelta(days=7):
            del events[eid]

    ICS_FILE.parent.mkdir(exist_ok=True)
    ICS_FILE.write_text(build_ics(events), encoding="utf-8", newline="")
    state["initialized"] = True
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")

    # Benachrichtigung
    if first_run:
        notify(f"Radar eingerichtet. {len(events)} Events sind im Kalender.", "Muenchen-Radar")
    elif new_events:
        new_events.sort(key=lambda e: e["start"])
        limit = int(cfg.get("notify", {}).get("max_events_per_message", 8))
        lines = []
        for ev in new_events[:limit]:
            d = dt.date.fromisoformat(ev["start"][:10]).strftime("%d.%m.%Y")
            where = f" ({ev['location']})" if ev["location"] else ""
            lines.append(f"{d}: {ev['name']}{where}")
        if len(new_events) > limit:
            lines.append(f"... und {len(new_events) - limit} weitere")
        notify("\n".join(lines), "Neue Events in Muenchen")

    print(f"Fertig: {len(events)} Events im Kalender, {len(new_events)} neu.")


if __name__ == "__main__":
    sys.exit(main())
