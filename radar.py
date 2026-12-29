"""München Event-Radar, Version 0.2 (ohne KI)

Ablauf:
  1. Seiten aus config.yaml abrufen
  2. Darin versteckte Event-Daten (schema.org / JSON-LD) auslesen;
     liefert eine Seite keine, wird die sichtbare Terminliste gelesen
     (Überschrift = Titel, Datumszeile darunter = Termin)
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
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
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
STATE_VERSION = 5
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; MuenchenEventRadar/0.1)"}


# ---------- Abrufen und Auslesen ----------

def url_variants(url):
    """Die Adresse selbst, dann dieselbe mit/ohne 'www.' (hilft bei falschen Zertifikaten)."""
    yield url
    parts = urlsplit(url)
    host = parts.netloc
    alt = host[4:] if host.startswith("www.") else "www." + host
    yield urlunsplit(parts._replace(netloc=alt))


def fetch(url):
    last = None
    for candidate in url_variants(url):
        try:
            for _ in range(2):
                try:
                    r = requests.get(candidate, headers=HEADERS, timeout=45)
                    r.raise_for_status()
                    return r.text
                except requests.exceptions.SSLError:
                    raise
                except requests.exceptions.HTTPError as e:
                    if e.response is not None and e.response.status_code in (401, 403, 404, 410):
                        raise
                    last = e
                    time.sleep(2)
                except requests.RequestException as e:
                    last = e
                    time.sleep(2)
            raise last
        except requests.exceptions.SSLError as e:
            last = e
            continue
    raise last


DATE = r"(\d{1,2})\.(\d{1,2})\.(\d{4})"
RE_RANGE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(?:(\d{4}))?\s*(?:-|–|bis)\s*" + DATE)
RE_DATE = re.compile(DATE)
RE_TIME = re.compile(r"(\d{1,2}):(\d{2})(?:\s*(?:-|–|bis)\s*(\d{1,2}):(\d{2}))?")
SKIP_LINES = {"tickets", "details", "mehr erfahren", "mehr", "zur story", "ticket-informationen"}
T_MARK, U_MARK = "@@T@@", "@@U@@"


def list_lines(html):
    """Seitentext zeilenweise; Überschriften (h2-h4) werden mit Titel und Link markiert."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
        tag.decompose()
    for h in soup.find_all(["h2", "h3", "h4"]):
        title = re.sub(r"\s+", " ", h.get_text(" ", strip=True))
        a = h.find("a", href=True) or h.find_parent("a")
        href = a["href"] if a else ""
        h.replace_with(f"\n{T_MARK}{title}{U_MARK}{href}\n")
    text = soup.get_text("\n")
    return [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n") if ln.strip()]


def extract_list_events(html, base_url, source_name):
    """Liest Terminlisten: Überschrift als Titel, Datumszeile(n) darunter als Termin.
    Mehrere aufeinanderfolgende Tage desselben Titels werden zu einem Event zusammengefasst."""
    lines = list_lines(html)
    title = url = None
    entries = []  # (titel, url, datum_start, datum_ende, zeit_start, zeit_ende, ort)
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith(T_MARK):
            t, _, u = ln[len(T_MARK):].partition(U_MARK)
            title, url = t.strip(), (urljoin(base_url, u) if u else base_url)
            i += 1
            continue
        d1 = d2 = None
        m = RE_RANGE.search(ln)
        try:
            if m:
                year2 = int(m.group(6))
                year1 = int(m.group(3)) if m.group(3) else year2
                d1 = dt.date(year1, int(m.group(2)), int(m.group(1)))
                d2 = dt.date(year2, int(m.group(5)), int(m.group(4)))
            else:
                m = RE_DATE.search(ln)
                if m:
                    d1 = d2 = dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            d1 = d2 = None
        if title and d1 and 3 <= len(title) <= 150:
            rest = ln[m.end():] if m else ""
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            tm = RE_TIME.search(rest) or RE_TIME.match(nxt)
            place = ""
            for cand in lines[i + 1:i + 6]:
                low = cand.lower()
                if cand.startswith(T_MARK):
                    break  # nächster Eintrag beginnt
                if (RE_DATE.search(cand) or low in SKIP_LINES or low in ("uhr", "bis")
                        or re.fullmatch(r"\d{1,2}:\d{2}.*", cand) or len(cand) > 80
                        or not re.search(r"[A-Za-zÄÖÜäöüß]", cand)):
                    continue
                place = cand
                break
            entries.append((title, url, d1, d2, tm, place))
        i += 1

    # gleiche Titel mit lückenlos aufeinanderfolgenden Tagen zusammenfassen
    events = []
    by_title = {}
    for e in entries:
        by_title.setdefault((e[0], e[1]), []).append(e)
    for (t, u), items in by_title.items():
        items.sort(key=lambda e: e[2])
        group = [items[0]]
        groups = [group]
        for e in items[1:]:
            if (e[2] - group[-1][3]).days <= 1:
                group.append(e)
            else:
                group = [e]
                groups.append(group)
        for g in groups:
            first, last = g[0], g[-1]
            single = len(g) == 1 and first[2] == first[3]
            if single and first[4]:
                hh, mm = int(first[4].group(1)), int(first[4].group(2))
                start = f"{first[2].isoformat()}T{hh:02d}:{mm:02d}:00"
                end = None
                if first[4].group(3):
                    end = f"{first[2].isoformat()}T{int(first[4].group(3)):02d}:{int(first[4].group(4)):02d}:00"
            else:
                start, end = first[2].isoformat(), (last[3].isoformat() if last[3] != first[2] else None)
            node = {"name": t, "startDate": start, "endDate": end,
                    "location": first[5], "url": u, "description": ""}
            ev = node_to_event(node, source_name, base_url)
            if ev:
                events.append(ev)
    return events


MONTHS = {"januar": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5, "juni": 6,
          "juli": 7, "august": 8, "september": 9, "oktober": 10, "november": 11, "dezember": 12}
MON = "(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + ")"
P_CROSS = re.compile(r"(\d{1,2})\.\s*" + MON + r"\s*(?:bis|-|–)\s*(\d{1,2})\.\s*" + MON + r"\s+(\d{4})", re.I)
P_SAME = re.compile(r"(\d{1,2})\.?\s*(?:/|und|&|bis|-|–)\s*(\d{1,2})\.\s*" + MON + r"\s+(\d{4})", re.I)
P_NAME = re.compile(r"(\d{1,2})\.\s*" + MON + r"\s+(\d{4})", re.I)


def find_dates(text):
    """Findet Datumsangaben MIT Jahreszahl (Tag.Monat.Jahr, '8./9. Mai 2027', '18. Sept bis 3. Okt 2027').
    Angaben ohne Jahr werden bewusst ignoriert, damit alte Meldungen keine falschen Termine erzeugen."""
    found = []

    def run(pattern, build):
        nonlocal text
        spans = []
        for m in pattern.finditer(text):
            try:
                found.append(build(m))
            except ValueError:
                pass
            spans.append(m.span())
        chars = list(text)
        for a, b in spans:
            for k in range(a, b):
                chars[k] = " "
        text = "".join(chars)

    mo = lambda name: MONTHS[name.lower()]
    run(P_CROSS, lambda m: (dt.date(int(m.group(5)) - (1 if mo(m.group(2)) > mo(m.group(4)) else 0), mo(m.group(2)), int(m.group(1))),
                            dt.date(int(m.group(5)), mo(m.group(4)), int(m.group(3)))))
    run(P_SAME, lambda m: (dt.date(int(m.group(4)), mo(m.group(3)), int(m.group(1))),
                           dt.date(int(m.group(4)), mo(m.group(3)), int(m.group(2)))))
    run(RE_RANGE, lambda m: (dt.date(int(m.group(3)) if m.group(3) else int(m.group(6)) - (1 if int(m.group(2)) > int(m.group(5)) else 0),
                                     int(m.group(2)), int(m.group(1))),
                             dt.date(int(m.group(6)), int(m.group(5)), int(m.group(4)))))
    run(P_NAME, lambda m: (dt.date(int(m.group(3)), mo(m.group(2)), int(m.group(1))),) * 2)
    run(RE_DATE, lambda m: (dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1))),) * 2)
    return found


NY_CROSS = re.compile(r"(\d{1,2})\.\s*" + MON + r"\s*(?:bis|-|–)\s*(\d{1,2})\.\s*" + MON, re.I)
NY_SAME = re.compile(r"(\d{1,2})\.?\s*(?:/|und|&|bis|-|–)\s*(\d{1,2})\.\s*" + MON, re.I)


def find_dates_noyear(text, today):
    """Rückfallebene: Zeiträume ohne Jahr ('29. Juli bis 7. August'; Einzeldaten ohne Jahr sind zu unsicher). Das Jahr wird auf das nächste
    passende gesetzt, aber nur, wenn es irgendwo auf der Seite vorkommt (z.B. 'MASH 2027')."""
    found = []
    mo = lambda name: MONTHS[name.lower()]
    original = text

    def resolve(d1, m1, d2, m2):
        for y in (today.year, today.year + 1):
            try:
                a = dt.date(y - (1 if m1 > m2 else 0), m1, d1)
                b = dt.date(y, m2, d2)
            except ValueError:
                return None
            if b >= today:
                return (a, b) if str(y) in original and a <= b else None
        return None

    blank = text
    for pattern, build in (
        (NY_CROSS, lambda m: resolve(int(m.group(1)), mo(m.group(2)), int(m.group(3)), mo(m.group(4)))),
        (NY_SAME, lambda m: resolve(int(m.group(1)), mo(m.group(3)), int(m.group(2)), mo(m.group(3)))),
    ):
        spans = []
        for m in pattern.finditer(blank):
            r = build(m)
            if r:
                found.append(r)
            spans.append(m.span())
        chars = list(blank)
        for a, b in spans:
            for k in range(a, b):
                chars[k] = " "
        blank = "".join(chars)
    return found


def extract_single_events(html, src, today, horizon):
    """Für Seiten eines einzelnen Festes: die nächsten Termine aus dem Text lesen."""
    soup = BeautifulSoup(html, "html.parser")
    parts = []
    for m in soup.find_all("meta"):
        if (m.get("name") in ("description",) or m.get("property") in ("og:description", "og:title")) and m.get("content"):
            parts.append(m["content"])
    if soup.title and soup.title.string:
        parts.append(soup.title.string)
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    parts.append(soup.get_text("\n"))
    text = re.sub(r"[ \t\r\f\v]+", " ", "\n".join(parts))
    explicit = [(a, b) for a, b in find_dates(text) if b >= today and a <= horizon and a <= b]
    if not explicit:  # nur wenn gar keine Angabe mit Jahr gefunden wurde
        explicit = [(a, b) for a, b in find_dates_noyear(text, today) if a <= horizon]
    upcoming = sorted(set(explicit))
    events = []
    for a, b in upcoming[: int(src.get("max_events", 3))]:
        node = {"name": src.get("event_name", src["name"]), "startDate": a.isoformat(),
                "endDate": b.isoformat() if b != a else None, "location": src.get("location", ""),
                "url": src["url"], "description": "Datum automatisch von der Webseite gelesen, bitte prüfen."}
        ev = node_to_event(node, src["name"], src["url"])
        if ev:
            events.append(ev)
    return events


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


def end_date(ev):
    """Letzter Tag der Veranstaltung (bei eintägigen Events der Starttag)."""
    s = ev["end"] if ev.get("end") else ev["start"]
    d = dt.date.fromisoformat(s[:10])
    return max(d, start_date(ev))


def is_relevant(ev, source_cfg, interests):
    name = ev["name"].lower()
    text = " ".join([name, ev["location"], ev["description"]]).lower()
    if any(k in name for k in interests.get("exclude_keywords", [])):
        return False
    if source_cfg.get("trust_all"):
        return True
    if any(v in text for v in interests.get("big_venues", [])):
        return True
    if any(k in text for k in interests.get("include_keywords", [])):
        return True
    if any(re.search(r"\b" + re.escape(w) + r"\b", text) for w in interests.get("include_words", [])):
        return True
    return mentions_artist(text, interests)


_ARTIST_CACHE = {}


def mentions_artist(text, interests):
    """True, wenn einer der Künstler aus interests.artists als ganzes Wort vorkommt."""
    names = tuple(sorted(a.lower() for a in interests.get("artists", []) or []))
    if not names:
        return False
    if names not in _ARTIST_CACHE:
        _ARTIST_CACHE[names] = re.compile("|".join(r"(?<!\w)" + re.escape(n) + r"(?!\w)" for n in names))
    return bool(_ARTIST_CACHE[names].search(text.lower()))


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
        note = ev.get("description") or ""
        lines.append("DESCRIPTION:" + esc(f"Quelle: {ev['source']}\n{note}\n{ev.get('url', '')}".strip()))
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


def name_key(name):
    return re.sub(r"[^a-z0-9äöüß]", "", name.lower())[:8]


def is_duplicate(events, ev):
    """Gleicher Anfang im Namen und überlappende Tage (±1) gelten als dasselbe Event."""
    k = name_key(ev["name"])
    a, b = start_date(ev), end_date(ev)
    for other in events.values():
        if name_key(other["name"]) != k:
            continue
        if start_date(other) <= b + dt.timedelta(days=1) and a <= end_date(other) + dt.timedelta(days=1):
            return True
    return False


def manual_events(cfg):
    """Fest hinterlegte Events aus config.yaml (manual_events), z.B. Highlights-Listen."""
    label = cfg.get("manual_label", "Handliste")
    out = []
    for item in cfg.get("manual_events") or []:
        node = {"name": item["name"], "startDate": str(item["start"]),
                "endDate": str(item["end"]) if item.get("end") else None,
                "location": item.get("location", ""), "url": item.get("url", ""),
                "description": item.get("note", cfg.get("manual_note", ""))}
        ev = node_to_event(node, label, item.get("url", ""))
        if ev:
            ev["manual"] = True
            out.append(ev)
    return out


def source_urls(src, today):
    """Normalerweise eine Adresse; mit 'months' eine pro Monat (für Seiten mit Datumsfilter)."""
    pages = int(src.get("pages", 0))
    if pages:
        sep = "&" if "?" in src["url"] else "?"
        return [src["url"]] + [f"{src['url']}{sep}page={i}" for i in range(1, pages)]
    n = int(src.get("months", 0))
    if not n:
        return [src["url"]]
    p = src.get("month_params", {"start": "startDate", "end": "endDate"})
    urls = [src["url"]]
    y, m = today.year, today.month
    for i in range(n):
        first = today if i == 0 else dt.date(y, m, 1)
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        last_day = dt.date(ny, nm, 1) - dt.timedelta(days=1)
        s_ts = int(dt.datetime.combine(first, dt.time(0, 0), BERLIN).timestamp())
        e_ts = int(dt.datetime.combine(last_day, dt.time(23, 59, 59), BERLIN).timestamp())
        urls.append(f"{src['url']}?{p['start']}={s_ts}&{p['end']}={e_ts}")
        y, m = ny, nm
    return urls


def collect(src, cfg, today):
    """Gibt (Liste von Events, Verfahren) zurück. parser: auto | structured | list | single"""
    urls = source_urls(src, today)
    horizon = today + dt.timedelta(days=int(cfg.get("horizon_days", 400)))
    mode = src.get("parser", "auto")
    structured, listed, single, last_err, ok, streak = [], [], [], None, 0, 0
    for i, u in enumerate(urls):
        if i:
            time.sleep(1)
        try:
            html = fetch(u)
        except Exception as e:
            last_err = e
            streak += 1
            if streak >= 2 and i >= 1 and len(urls) > 2:
                break  # Seite lehnt die Anfragen ab, weitere Versuche sparen wir uns
            continue
        streak = 0
        ok += 1
        for node in extract_event_nodes(html):
            ev = node_to_event(node, src["name"], src["url"])
            if ev:
                structured.append(ev)
        if mode in ("auto", "list"):
            for ev in extract_list_events(html, u, src["name"]):
                if src.get("location") and not ev["location"].strip(" -–"):
                    ev["location"] = src["location"]
                listed.append(ev)
        if mode == "single":
            single.extend(extract_single_events(html, src, today, horizon))
    if not ok:
        raise last_err
    if ok < len(urls):
        print(f"  ({src['name']}: {ok} von {len(urls)} Seiten geladen)")
    if mode == "single":
        return single, "Datum von Seite"
    if mode == "structured" or (mode == "auto" and structured):
        return structured, "strukturiert"
    return listed, "Terminliste"


# ---------- Beobachter: neue Ankündigungen und Ticketverkauf ----------

MONATE = r"(?:jan(?:uar)?|feb(?:ruar)?|mär(?:z)?|mar|apr(?:il)?|mai|jun(?:i)?|jul(?:i)?|aug(?:ust)?|sep(?:t(?:ember)?)?|okt(?:ober)?|nov(?:ember)?|dez(?:ember)?)"
DATE_RE = re.compile(r"\b\d{1,2}\.\s?\d{1,2}\.(?:\d{2,4})?|\b\d{1,2}\.?\s?" + MONATE + r"\b|\b20(?:26|27|28)\b", re.I)
TICKET_RE = re.compile(r"vorverkauf|ticketverkauf|tickets? (?:ab|ab sofort|erhältlich|sichern)|presale|pre-sale|ab sofort|jetzt (?:buchen|tickets)|on sale|tickets? on sale|zusatzshow|zusatztermin|neu angekündigt|just announced", re.I)


def page_lines(html):
    """Sichtbare Textzeilen einer Seite, ohne Skripte und Menüs."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "nav", "footer", "header", "svg"]):
        t.decompose()
    out, seen = [], set()
    for raw in soup.get_text("\n").splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if 6 <= len(line) <= 200 and line.lower() not in seen:
            seen.add(line.lower())
            out.append(line)
    return out


def watch_pages(cfg, state):
    """Prüft die Seiten aus 'watch' auf neue Zeilen mit Datum oder Ticket-Hinweis.
    Liefert Meldungen als Liste von (Seitenname, Zeile, ist_ticket)."""
    seen_all = state.setdefault("watch", {})
    alerts = []
    for w in cfg.get("watch") or []:
        name = w["name"]
        terms = [t.lower() for t in (w.get("terms") or [])]
        try:
            lines = page_lines(fetch(w["url"]))
        except Exception as e:
            print(f"Beobachter {name}: FEHLER ({type(e).__name__}: {str(e)[:120]})")
            continue
        picked = []
        for line in lines:
            low = line.lower()
            if terms:
                if any(t in low for t in terms):
                    picked.append(line)
            elif DATE_RE.search(line) or TICKET_RE.search(line) or mentions_artist(line, cfg.get("interests", {})):
                picked.append(line)
        hashes = {hashlib.sha1(l.lower().encode("utf-8")).hexdigest()[:12] for l in picked}
        first_time = name not in seen_all
        known = set(seen_all.get(name, []))
        new = [l for l in picked if hashlib.sha1(l.lower().encode("utf-8")).hexdigest()[:12] not in known]
        seen_all[name] = sorted(known | hashes)[-3000:]
        print(f"Beobachter {name}: {len(lines)} Zeilen, {len(picked)} auffällig, " +
              ("zum ersten Mal gesehen (still gespeichert)" if first_time else f"{len(new)} neu"))
        if first_time:
            continue
        for l in new[: int(w.get("max_lines", 4))]:
            alerts.append((name, l, bool(TICKET_RE.search(l))))
            print(f"   ! {l[:110]}")
    return alerts


# ---------- Hauptablauf ----------

def main():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    state = {"initialized": False, "events": {}, "watch": {}, "version": STATE_VERSION}
    if STATE_FILE.exists():
        old = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if old.get("version") == STATE_VERSION:
            state = old
        else:
            print("Hinweis: Filter wurde geändert, die Eventliste wird neu aufgebaut.")
    first_run = not state.get("initialized")
    events = state["events"]

    today = dt.datetime.now(BERLIN).date()
    horizon = today + dt.timedelta(days=int(cfg.get("horizon_days", 400)))
    new_events = []

    print(f"=== Lauf am {today} (erster Lauf: {first_run}) ===")
    manual_new = 0
    for ev in manual_events(cfg):
        if end_date(ev) < today - dt.timedelta(days=1) or start_date(ev) > horizon:
            continue
        eid = event_id(ev)
        if eid not in events:
            events[eid] = ev
            new_events.append(ev)
            manual_new += 1
    print(f"Handliste: {len(cfg.get('manual_events') or [])} Einträge, {manual_new} neu")
    for src in cfg["sources"]:
        found = kept = new = 0
        try:
            candidates, how = collect(src, cfg, today)
            detail = []
            for ev in candidates:
                found += 1
                if not (end_date(ev) >= today - dt.timedelta(days=1) and start_date(ev) <= horizon):
                    continue
                relevant = is_relevant(ev, src, cfg["interests"])
                detail.append(f"   {'+' if relevant else '-'} {ev['start'][:10]} {ev['name'][:45]} [{ev['location'][:25]}]")
                if not relevant:
                    continue
                kept += 1
                eid = event_id(ev)
                if eid not in events and not is_duplicate(events, ev):
                    events[eid] = ev
                    new_events.append(ev)
                    new += 1
            print(f"{src['name']} ({how}): {found} gefunden, {kept} relevant, {new} neu")
            if how != "strukturiert" and cfg.get("log_events", True):
                for line in detail[:12]:
                    print(line)
        except Exception as e:  # eine kaputte Quelle darf nicht alles stoppen
            print(f"{src['name']}: FEHLER ({type(e).__name__}: {str(e)[:160]})")

    alerts = watch_pages(cfg, state)

    # Vergangenes aufräumen
    for eid in list(events):
        ev = events[eid]
        if end_date(ev) < today - dt.timedelta(days=7):
            del events[eid]

    ICS_FILE.parent.mkdir(exist_ok=True)
    ICS_FILE.write_text(build_ics(events), encoding="utf-8", newline="")
    state["initialized"] = True
    state["version"] = STATE_VERSION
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

    if alerts and not first_run:
        limit = int(cfg.get("notify", {}).get("max_watch_lines", 10))
        lines = [f"{n}: {l}" for n, l, _ in alerts[:limit]]
        if len(alerts) > limit:
            lines.append(f"... und {len(alerts) - limit} weitere")
        ticket = any(t for _, _, t in alerts)
        notify("\n".join(lines), "Ticketverkauf / neue Ankuendigung" if ticket else "Neues bei Veranstaltern")

    print(f"Fertig: {len(events)} Events im Kalender, {len(new_events)} neu.")


if __name__ == "__main__":
    sys.exit(main())
