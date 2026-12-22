#!/usr/bin/env python3
"""LTA political calendar watcher.

Checks every source in watcher/sources.json and:
  * structured official sources (eSCRIBE council systems, .ics feeds, WordPress event
    calendars, schema.org event markup) -> upserted straight into data/events.json
  * everything else (party news pages, Elections Alberta notices, newspapers) -> read by
    the AI reader -> data/pending.json for a person to approve (watcher/review.py)

AI safeguards
  * The AI must quote the exact sentence it relied on. If that quote is not found word for
    word in the page text, the item is thrown away.
  * AI items never publish on their own.
  * Newspaper items keep only the facts (title, date, place) and a link, never article text.

Usage:
  python3 watcher/watch.py                 # check everything
  python3 watcher/watch.py --only abndp-events
  python3 watcher/watch.py --fixture-dir watcher/fixtures   # offline test run

Environment:
  ANTHROPIC_API_KEY   needed for ai_page / ai_news sources (skipped without it)
  LTA_AI_MODEL        defaults to claude-sonnet-5-5
"""
import argparse, datetime as dt, hashlib, html, json, os, pathlib, re, sys, time, urllib.request, urllib.error

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATE = DATA / "watch_state.json"
AB = dt.timezone(dt.timedelta(hours=-6))  # Alberta: UTC-6 year-round since 2026
UA = "LTA-Political-Calendar/1.0 (+https://www.letstalkalberta.com; letstalkalberta@gmail.com)"
MODEL = os.environ.get("LTA_AI_MODEL", "claude-sonnet-5-5")
TODAY = dt.datetime.now(AB).date()
FIXTURES = pathlib.Path(os.environ["LTA_FIXTURES"]) if os.environ.get("LTA_FIXTURES") else None  # offline testing

# ---------------------------------------------------------------- io helpers
def _p(*a, **k):
    if sys.stdout: print(*a, **k)

def jload(p, default):
    try: return json.loads(pathlib.Path(p).read_text())
    except FileNotFoundError: return default
def jsave(p, obj): pathlib.Path(p).write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")

def fetch(url, data=None, headers=None, timeout=30):
    if FIXTURES:
        f = FIXTURES / (hashlib.sha1(url.encode()).hexdigest()[:12] + ".txt")
        named = FIXTURES / (re.sub(r"[^a-z0-9]+", "_", url.lower()).strip("_")[:80] + ".txt")
        for c in (named, f):
            if c.exists(): return c.read_text()
        raise FileNotFoundError(f"no fixture for {url} (expected {named.name})")
    h = {"User-Agent": UA, "Accept": "*/*"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")

def page_text(raw_html):
    s = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t ]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()

def slug(*parts):
    s = "-".join(str(p) for p in parts if p)
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:90]

def iso(d):
    """Return ISO string with -06:00 offset for datetimes; plain date for dates."""
    if isinstance(d, dt.datetime):
        if d.tzinfo is None: d = d.replace(tzinfo=AB)
        return d.astimezone(AB).isoformat(timespec="minutes")
    return d.isoformat()

PRIORITIES = ("info", "public", "civic")  # informational · public event · civic participation
TYPE_PRIORITY = {"election": "civic", "by-election": "civic", "referendum": "civic", "agm": "civic", "convention": "civic",
                 "nomination": "civic", "leadership": "civic", "deadline": "civic",
                 "council": "public", "town-hall": "public", "board": "public",
                 "committee": "info", "other": "info"}

# Constituency association meetings (AGMs and other CA meetings) from a party's own website are checked
# automatically and published as civic participation (Chris's decision, Dec 22, 2026). The AI reader's usual
# proof still has to pass first: the date and the meeting's name must be copied word for word from the page.
CA_RE = re.compile(r"\b(agm|a\.g\.m\.|annual general meeting|special general meeting|general meeting of (the )?members|constituency association|"
                   r"constituency board|riding association|electoral district association|board of directors meeting|\bca\b (meeting|agm|board)|"
                   r"\b[a-z]+ (ucp|ndp|tory|liberal|green|wildrose|republican) (constituency|riding|ca)\b)", re.I)
AGM_RE = re.compile(r"\b(agm|a\.g\.m\.|annual general meeting)\b", re.I)
CA_AUTO_NOTE = ("Constituency association meeting read from the party's own website. Its date and name were found word for word "
                "on the page. Published automatically, not reviewed by a person.")

def is_ca_meeting(ev, src):
    """A CA meeting or AGM found on a party's own site (not a newspaper), with the AI's quotes already proven."""
    if not src or src.get("kind") == "ai_news" or (src.get("level") != "party" and not src.get("party")): return False
    if (ev.get("source") or {}).get("kind") == "secondary": return False
    rv = ev.get("review") or {}
    if rv.get("confidence") == "low": return False
    if not rv.get("evidence_quote") or not rv.get("name_quote"): return False
    text = " ".join([ev.get("title") or "", rv.get("name_quote") or ""])
    return ev.get("type") == "agm" or bool(CA_RE.search(text))

def mark_ca_meeting(ev):
    """Publish-ready form of an automatically checked CA meeting."""
    if ev.get("type") != "agm" and AGM_RE.search(" ".join([ev.get("title") or "", (ev.get("review") or {}).get("name_quote") or ""])):
        ev["type"] = "agm"
    ev["priority"] = "civic"; ev["verified"] = True
    ev.setdefault("review", {})["auto"] = CA_AUTO_NOTE
    return ev

def default_priority(ev, src=None):
    if src and src.get("priority") in PRIORITIES: return src["priority"]
    return TYPE_PRIORITY.get(ev.get("type", "other"), "info")

def base_event(src, **kw):
    ev = {
        "type": src.get("type", "other"),
        "level": src.get("level") if src.get("level") in ("federal", "provincial", "municipal", "party") else "provincial",
        "jurisdiction": src.get("jurisdiction") or (src.get("level") if src.get("level") in ("federal", "provincial", "municipal") else "provincial"),
        "party": src.get("party"),
        "region": src.get("region"), "location": {}, "description": "", "candidates": [], "links": [],
        "source": {"name": src["name"], "url": src.get("page", src["url"]), "kind": "primary", "checked": TODAY.isoformat()},
        "status": "scheduled", "verified": True, "origin": "watcher:" + src["id"],
    }
    ev.update(kw)
    ev.setdefault("priority", default_priority(ev, src))
    return ev

# ---------------------------------------------------------------- structured readers
def read_escribe(src):
    """eSCRIBE (used by Calgary and Edmonton). The public calendar page loads meetings from
    MeetingsCalendarView.aspx/GetCalendarMeetings. Field names below cover the variants seen
    in the wild; confirm against the live site on first run (status: needs_check)."""
    start, end = TODAY - dt.timedelta(days=7), TODAY + dt.timedelta(days=120)
    body = json.dumps({"calendarStartDate": start.isoformat(), "calendarEndDate": end.isoformat()}).encode()
    raw = fetch(src["url"].rstrip("/") + "/MeetingsCalendarView.aspx/GetCalendarMeetings", data=body,
                headers={"Content-Type": "application/json; charset=utf-8"})
    data = json.loads(raw)
    rows = data.get("d", data) if isinstance(data, dict) else data
    out = []
    for m in rows or []:
        name = m.get("MeetingName") or m.get("Name") or m.get("title")
        s = m.get("StartDate") or m.get("start")
        if not (name and s): continue
        sd = parse_any(s); ed = parse_any(m.get("EndDate") or m.get("end") or "") or None
        if not sd: continue
        mid = m.get("ID") or m.get("Id") or m.get("id")
        link = m.get("Url") or (f'{src["url"].rstrip("/")}/Meeting.aspx?Id={mid}&lang=English' if mid else src["url"])
        if link and link.startswith("/"): link = src["url"].rstrip("/") + link
        t = "committee" if re.search(r"committee|commission|board", name, re.I) and not re.search(r"council", name, re.I) else "council"
        out.append(base_event(src, id=slug(src["id"], name, sd.date()), title=f'{src.get("region","")} {name}'.strip(),
                              type=t, start=iso(sd), end=iso(ed) if ed else None,
                              location={"name": m.get("Location") or m.get("location") or ""},
                              description=f'Public {name} meeting. Agendas are posted on the city\'s meeting site before the meeting.',
                              links=[{"label": "Meeting page, agenda and live stream", "url": link}]))
    return out

def read_ics(src):
    raw = fetch(src["url"]); out = []
    raw = re.sub(r"\r?\n[ \t]", "", raw)  # unfold
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", raw, re.S):
        f = {}
        for line in block.strip().splitlines():
            if ":" not in line: continue
            k, v = line.split(":", 1); f[k.split(";")[0].upper()] = (k, v.replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";"))
        if "DTSTART" not in f or "SUMMARY" not in f: continue
        sd, allday = ics_dt(*f["DTSTART"]); ed, _ = ics_dt(*f["DTEND"]) if "DTEND" in f else (None, False)
        title = f["SUMMARY"][1].strip()
        ev = base_event(src, id=slug(src["id"], f.get("UID", ("", title))[1], sd), title=title,
                        start=iso(sd), end=iso(ed) if ed else None, all_day=allday,
                        location={"name": f.get("LOCATION", ("", ""))[1]},
                        description=f.get("DESCRIPTION", ("", ""))[1][:1500])
        if "URL" in f: ev["links"] = [{"label": "Event page", "url": f["URL"][1]}]
        out.append(ev)
    return out

def ics_dt(key, val):
    if "VALUE=DATE" in key or re.fullmatch(r"\d{8}", val):
        return dt.datetime.strptime(val[:8], "%Y%m%d").date(), True
    if val.endswith("Z"):
        return dt.datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc), False
    return dt.datetime.strptime(val[:15], "%Y%m%dT%H%M%S").replace(tzinfo=AB), False  # TZID local -> Alberta

def read_wp_tribe(src):
    """WordPress 'The Events Calendar' REST API."""
    url = f'{src["url"].rstrip("/")}/wp-json/tribe/events/v1/events?per_page=50&start_date={TODAY.isoformat()}'
    data = json.loads(fetch(url)); out = []
    for e in data.get("events", []):
        sd = parse_any(e.get("start_date")); ed = parse_any(e.get("end_date"))
        if not sd: continue
        v = e.get("venue") or {}
        title = html.unescape(e.get("title", "")).strip()
        out.append(base_event(src, id=slug(src["id"], e.get("id"), title), title=title, type=guess_type(title),
                              start=iso(sd), end=iso(ed) if ed else None, all_day=bool(e.get("all_day")),
                              location={"name": html.unescape(v.get("venue", "") or ""), "address": ", ".join(x for x in [v.get("address"), v.get("city")] if x)},
                              region=v.get("city") or src.get("region"),
                              description=page_text(e.get("description", ""))[:1500],
                              links=[{"label": "Event page", "url": e.get("url", src["url"])}]))
    return out

def read_jsonld(src):
    raw = fetch(src["url"]); out = []
    for blob in re.findall(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', raw):
        try: data = json.loads(blob)
        except ValueError: continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for it in items:
            if not isinstance(it, dict) or "Event" not in str(it.get("@type", "")): continue
            sd = parse_any(it.get("startDate")); ed = parse_any(it.get("endDate"))
            if not sd: continue
            loc = it.get("location") or {}
            loc = loc[0] if isinstance(loc, list) and loc else loc
            addr = loc.get("address") if isinstance(loc, dict) else ""
            if isinstance(addr, dict): addr = ", ".join(v for k, v in addr.items() if k != "@type" and isinstance(v, str))
            out.append(base_event(src, id=slug(src["id"], it.get("name"), sd), title=it.get("name", ""), type=guess_type(it.get("name", "")),
                                  start=iso(sd), end=iso(ed) if ed else None,
                                  location={"name": loc.get("name", "") if isinstance(loc, dict) else str(loc), "address": addr or ""},
                                  description=page_text(str(it.get("description", "")))[:1500],
                                  links=[{"label": "Event page", "url": it.get("url", src["url"])}]))
    return out

def clean_structured(src, events):
    """Tidy events from official readers. Runs on the PC and again on the server, so fixes here
    apply even to PCs running an older app version."""
    base = src["url"].rstrip("/"); region = (src.get("region") or "").strip()
    for ev in events:
        if src["kind"] == "escribe":
            for l in ev.get("links", []):  # eSCRIBE sometimes returns a relative link that doesn't open
                m = re.search(r"[?&]Id=([0-9a-fA-F-]{8,})", l.get("url", ""))
                if m: l["url"] = f"{base}/Meeting.aspx?Id={m.group(1)}&lang=English"
            if ev.get("end", "") and re.search(r"T23:5\d", str(ev["end"])): ev["end"] = None  # placeholder end time
        if region and ev.get("title", "").startswith(f"{region} {region} "):
            ev["title"] = ev["title"][len(region) + 1:]
        if not ev.get("end"): ev.pop("end", None)
    return events

def parse_any(s):
    if not s: return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M%z", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(s.replace("Z", "+0000"), fmt)
            return d if d.tzinfo else d.replace(tzinfo=AB)
        except ValueError: pass
    m = re.match(r"/Date\((\d+)", s)  # .NET JSON date
    if m: return dt.datetime.fromtimestamp(int(m.group(1)) / 1000, AB)
    return None

def guess_type(title):
    t = title.lower()
    for k, v in (("annual general meeting", "agm"), ("agm", "agm"), ("nomination", "nomination"), ("convention", "convention"),
                 ("town hall", "town-hall"), ("leadership", "leadership"), ("by-election", "by-election"), ("byelection", "by-election"),
                 ("board meeting", "board"), ("council", "council")):
        if k in t: return v
    return "other"

# ---------------------------------------------------------------- AI reader
AI_TOOL = {
    "name": "report_events",
    "description": "Report political events in or affecting Alberta found in the page text.",
    "input_schema": {
        "type": "object",
        "properties": {
            "events": {"type": "array", "items": {"type": "object", "properties": {
                "title": {"type": "string"},
                "type": {"type": "string", "enum": ["election", "by-election", "referendum", "agm", "convention", "nomination", "council", "board", "committee", "town-hall", "leadership", "deadline", "other"]},
                "level": {"type": "string", "enum": ["federal", "provincial", "municipal", "party"]},
                "party_name": {"type": "string", "description": "Exact party name if the event belongs to a party, else empty"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "start_time": {"type": "string", "description": "HH:MM 24h Alberta time, or empty if not stated"},
                "end_time": {"type": "string"},
                "end_date": {"type": "string"},
                "location_name": {"type": "string"}, "address": {"type": "string"}, "region": {"type": "string"},
                "summary": {"type": "string", "description": "One or two plain sentences in your own words. Facts only."},
                "candidates": {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}, "party_name": {"type": "string"}, "status": {"type": "string"}}, "required": ["name"]}},
                "event_url": {"type": "string", "description": "Link to the event's own page if present in the text, else empty"},
                "evidence_quote": {"type": "string", "description": "A short passage copied EXACTLY, character for character, from the page text that states the date of this event."},
                "name_quote": {"type": "string", "description": "A short passage copied EXACTLY from the page text that names this specific event (its title or the meeting name). May be the same passage as evidence_quote when one line holds both."},
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]}
            }, "required": ["title", "type", "level", "date", "summary", "evidence_quote", "name_quote", "confidence"]}}
        }, "required": ["events"]
    }
}

AI_SYSTEM = """You extract political events for a non-partisan Alberta civic calendar run by Let's Talk Alberta.
Report only events that are explicitly stated in the page text with a specific date on or after {today}:
elections, by-elections, referendums, nomination deadlines, council and board meetings, party AGMs,
conventions, nomination meetings, leadership votes and public town halls connected to Alberta or to federal
politics in Alberta. Do not report fundraisers or social events unless they are a party's official meeting.
Rules:
- Never guess a date, time, place or candidate. If the text does not state it, leave the field empty.
- evidence_quote must be copied exactly from the text, character for character, and must contain the date.
- name_quote must be copied exactly from the text and must name this specific event, so a reviewer can find it on the page.
- Times are Alberta local time.
- summary must be your own neutral wording: no opinions, no adjectives about parties or people.
- If there are no qualifying events, return an empty list.
Always answer by calling the report_events tool exactly once, even when the list is empty. Do not answer in prose."""

def ai_extract(src, text):
    if os.environ.get("LTA_FAKE_AI_FILE"):  # offline testing only: canned AI answers keyed by source id
        return json.loads(pathlib.Path(os.environ["LTA_FAKE_AI_FILE"]).read_text()).get(src["id"], [])
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        _p(f"  [skip] {src['id']}: ANTHROPIC_API_KEY not set"); return []
    text = text[:60000]
    hint = " This is a news site: report only events the articles announce, never the article's own content." if src["kind"] == "ai_news" else ""
    body = {
        "model": MODEL, "max_tokens": 4000,
        "system": AI_SYSTEM.format(today=TODAY.isoformat()) + hint,
        "tools": [AI_TOOL], "tool_choice": {"type": "auto"},  # some models refuse a forced tool choice
        "messages": [{"role": "user", "content": f"Source: {src['name']} ({src['url']})\nToday: {TODAY.isoformat()}\n\nPAGE TEXT:\n{text}"}],
    }
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                res = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 529) and attempt < 2: time.sleep(10 * (attempt + 1)); continue
            detail = e.read()[:300].decode("utf-8", "replace")
            _p(f"  [error] AI call failed for {src['id']}: {e.code} {detail}")
            if e.code in (401, 403): raise RuntimeError("AI key was rejected (expired or revoked). Make a new key at console.anthropic.com and update ANTHROPIC_API_KEY in Render.")
            if e.code == 400 and "credit" in detail.lower(): raise RuntimeError("Anthropic account is out of credit. Add credit at console.anthropic.com.")
            raise RuntimeError(f"AI reader error {e.code}; will retry.")
    return parse_ai_reply(res)

def parse_ai_reply(res):
    """Read the events from the model's reply: the report_events tool call, or failing that a JSON
    object in its text. Anything else counts as 'no events' (and is logged)."""
    texts = []
    for block in res.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == "report_events":
            return (block.get("input") or {}).get("events", []) or []
        if block.get("type") == "text": texts.append(block.get("text", ""))
    text = "\n".join(texts)
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, dict) and isinstance(data.get("events"), list): return data["events"]
        except ValueError: pass
    if text.strip(): _p(f"  [note] AI answered without the tool: {text[:200]!r}")
    return []

def norm_ws(s): return re.sub(r"\s+", " ", s or "").strip().lower()

def ai_items_to_pending(src, items, text, parties):
    out, flat = [], norm_ws(text)
    for it in items:
        q = norm_ws(it.get("evidence_quote")); nq = norm_ws(it.get("name_quote"))
        if not q or q not in flat:
            _p(f"  [drop] date quote not found on page: {it.get('title')!r}"); continue
        if not nq or nq not in flat or len(nq) < 6:
            _p(f"  [drop] name quote not found on page: {it.get('title')!r}"); continue
        try: d = dt.date.fromisoformat(it["date"])
        except (ValueError, KeyError): _p(f"  [drop] bad date: {it.get('title')!r}"); continue
        if d < TODAY: continue
        pid = match_party(it.get("party_name") or "", parties) or src.get("party")
        st = it.get("start_time") or ""
        if re.fullmatch(r"\d{1,2}:\d{2}", st):
            start = iso(dt.datetime.combine(d, dt.time.fromisoformat(st.zfill(5)), AB)); all_day = False
            et = it.get("end_time") or ""; ed = it.get("end_date") or it["date"]
            end = iso(dt.datetime.combine(dt.date.fromisoformat(ed), dt.time.fromisoformat(et.zfill(5)), AB)) if re.fullmatch(r"\d{1,2}:\d{2}", et) else None
        else:
            start, all_day, end = d.isoformat(), True, (it.get("end_date") or None)
        is_news = src["kind"] == "ai_news"
        ev = base_event(src, id=slug(pid or src["id"], it["title"], d), title=it["title"].strip(), type=it["type"],
                        level=it["level"], jurisdiction=it["level"] if it["level"] != "party" else "provincial",
                        party=pid, region=it.get("region") or src.get("region"), start=start, end=end, all_day=all_day,
                        location={"name": it.get("location_name", ""), "address": it.get("address", "")},
                        description=it.get("summary", ""),
                        candidates=[{"name": c["name"], "party": match_party(c.get("party_name", ""), parties), "affiliation": c.get("party_name", ""), "status": c.get("status", "")} for c in it.get("candidates", [])],
                        links=[{"label": "Event page", "url": it["event_url"]}] if it.get("event_url", "").startswith("http") else [],
                        verified=False, origin="ai:" + src["id"])
        ev["priority"] = default_priority(ev, src)
        ev["source"]["kind"] = "secondary" if is_news else "primary"
        ev["review"] = {"evidence_quote": it.get("evidence_quote"), "name_quote": it.get("name_quote"), "confidence": it.get("confidence"), "found": dt.datetime.now(AB).isoformat(timespec="minutes"), "model": MODEL}
        if not ev["end"]: ev.pop("end")
        out.append(ev)
    return out

def match_party(name, parties):
    n = norm_ws(name)
    if not n: return None
    for p in parties:
        if n in (norm_ws(p["name"]), norm_ws(p["short"]), p["id"]) or norm_ws(p["name"]) in n: return p["id"]
    if "ndp" in n or "new democrat" in n: return "ab-ndp" if "alberta" in n else ("ndp" if "canada" in n else "ab-ndp")
    if "united conservative" in n or n == "ucp": return "ucp"
    return None

# ---------------------------------------------------------------- shared pieces (used by run(), the hub and the PCs)
READERS = {"escribe": read_escribe, "ics": read_ics, "wp_tribe": read_wp_tribe, "jsonld": read_jsonld}

def refresh_today():
    """Long-running processes (hub, desktop app) must not keep yesterday's date."""
    global TODAY
    TODAY = dt.datetime.now(AB).date()

def check_source(src, last_hash=None):
    """Read one source. Returns one of:
       {"kind": "structured", "events": [...]}            official reader worked
       {"kind": "ai", "hash": h, "text": text, "url": u}  page changed; needs the AI reader
       {"kind": "unchanged", "hash": h}                   page text same as last time
    Raises on network errors so the caller can report the failure."""
    refresh_today()
    kind = src["kind"]
    if kind in READERS:
        try:
            return {"kind": "structured", "events": clean_structured(src, READERS[kind](src))}
        except Exception as e:
            if src.get("fallback") != "ai_page": raise
            _p(f"  structured reader failed ({e}); falling back to AI reader")
    url = src.get("page", src["url"]) if kind in READERS else src["url"]
    text = page_text(fetch(url))
    h = hashlib.sha256(norm_ws(text).encode()).hexdigest()
    if last_hash == h: return {"kind": "unchanged", "hash": h}
    return {"kind": "ai", "hash": h, "text": text, "url": url}

# ---------------------------------------------------------------- duplicate detection
# The AI reader can word the same event differently on each read ("Notice of AGM: Taber-Warner",
# "Taber-Warner UCP Constituency AGM"), and councils rename meetings. Two events are the same when
# they start at the same minute (same day for all-day events), aren't from different parties, and
# their titles match once generic words are dropped. eSCRIBE meetings are matched by meeting Id.
_GENERIC = set("""a an and the of for to at in on by with notice meeting meetings annual general special agm
constituency association riding party parties membership members member alberta ab provincial federal
ucp united conservative conservatives ndp new democratic democrats progressive tory tories pc liberal liberals
green greens wildrose loyalty coalition republican independence advantage pro life solidarity communist
morning afternoon evening session online virtual in-person hybrid regular sitting-day""".split())
_MEETING_ID = re.compile(r"Meeting\.aspx\?Id=([0-9a-fA-F-]{8,})")

def _title_words(ev):
    return {w for w in re.split(r"[^a-z0-9]+", str(ev.get("title", "")).lower()) if w and w not in _GENERIC}

def _when(ev):
    s = str(ev.get("start", ""))
    return s[:10] if ev.get("all_day") or len(s) <= 10 else s[:16]

def _meeting_id(ev):
    m = _MEETING_ID.search(json.dumps([ev.get("links"), ev.get("source", {}).get("url")]))
    return m.group(1).lower() if m else None

def same_event(a, b):
    if str(a.get("start", ""))[:10] != str(b.get("start", ""))[:10]: return False
    ma, mb = _meeting_id(a), _meeting_id(b)
    if ma and mb: return ma == mb
    if a.get("party") and b.get("party") and a["party"] != b["party"]: return False
    wa, wb = _when(a), _when(b)
    if len(wa) == len(wb) and wa != wb: return False
    ta, tb = _title_words(a), _title_words(b)
    if not ta or not tb: return bool(a.get("party")) and a.get("party") == b.get("party")
    if ta <= tb or tb <= ta: return True
    return len(ta & tb) / len(ta | tb) >= 0.6

def _keep_rank(ev):
    """Lower wins: hand-entered or seed, then official readers, then reviewed AI, then automatic AI;
    among equals the most recently checked (a renamed council meeting keeps its new name)."""
    o = ev.get("origin") or ""
    tier = 0 if not o or o.startswith("manual") else 1 if o.startswith("watcher:") else 2 if ev.get("review", {}).get("approved_by") else 3
    checked = str(ev.get("source", {}).get("checked", ""))
    return (tier, "".join(chr(255 - ord(c)) for c in checked), ev.get("id", ""))

def dedupe(events, against=()):
    """Return (kept, dropped). Items matching anything in `against` are dropped too."""
    kept, dropped = [], []
    for ev in sorted(events, key=_keep_rank):
        if any(same_event(ev, k) for k in kept) or any(same_event(ev, k) for k in against): dropped.append(ev)
        else: kept.append(ev)
    return kept, dropped

def dedupe_files():
    """Clean duplicates out of events.json and pending.json. Returns how many were removed."""
    ev = jload(DATA / "events.json", {"events": []}); pd = jload(DATA / "pending.json", {"pending": [], "rejected_ids": []})
    kept, d1 = dedupe(ev["events"]); pkept, d2 = dedupe(pd["pending"], against=kept)
    if d1:
        ev["events"] = sorted(kept, key=lambda e: str(e["start"])); jsave(DATA / "events.json", ev)
    if d2:
        pd["pending"] = pkept; jsave(DATA / "pending.json", pd)
    return len(d1) + len(d2)

class Store:
    """events.json + pending.json + change log, with the merge rules in one place."""
    def __init__(self):
        refresh_today()
        self.events_doc = jload(DATA / "events.json", {"events": []})
        self.pending_doc = jload(DATA / "pending.json", {"pending": [], "rejected_ids": []})
        self.by_id = {e["id"]: e for e in self.events_doc["events"]}
        self.pend_ids = {e["id"] for e in self.pending_doc["pending"]} | set(self.pending_doc.get("rejected_ids", []))
        self.changes = []; self.added = self.updated = self.queued = 0

    def merge_structured(self, events, src_id=None):
        if src_id and events:
            # A future meeting the source no longer lists was cancelled or replaced: take it off.
            # Only within the dates the source just returned, so a short listing can't wipe later ones.
            seen = {e["id"] for e in events}
            last = max(str(e.get("start", ""))[:10] for e in events)
            for old in list(self.by_id.values()):
                d = str(old.get("start", ""))[:10]
                if old.get("origin") == "watcher:" + src_id and old["id"] not in seen and TODAY.isoformat() <= d <= last:
                    del self.by_id[old["id"]]; self.changes.append({"kind": "removed", "id": old["id"]})
        for ev in events:
            old = self.by_id.get(ev["id"])
            if old is None:
                self.by_id[ev["id"]] = ev; self.added += 1; self.changes.append({"kind": "new", "id": ev["id"]})
            elif old.get("origin", "").startswith("watcher:") and (old.get("start"), old.get("end"), old.get("location")) != (ev.get("start"), ev.get("end"), ev.get("location")):
                ev["history"] = old.get("history", []) + [{"changed": TODAY.isoformat(), "was": {"start": old.get("start"), "end": old.get("end"), "location": old.get("location")}}]
                self.by_id[ev["id"]] = ev; self.updated += 1; self.changes.append({"kind": "changed", "id": ev["id"]})
            elif old.get("origin", "").startswith("watcher:"):
                for k in ("title", "links", "description", "type"):
                    if ev.get(k) is not None: old[k] = ev[k]
                if "end" not in ev: old.pop("end", None)
                old["source"]["checked"] = TODAY.isoformat()

    def accept_ai(self, src, items):
        """AI finds: publish if the source is an official listing, otherwise queue for review."""
        n = 0
        if not src.get("trusted"):
            ca = [ev for ev in items if is_ca_meeting(ev, src)]
            before = self.queued; self.queue([ev for ev in items if ev not in ca]); n = self.queued - before
            for ev in ca:
                if ev["id"] in self.by_id or any(same_event(ev, x) for x in self.by_id.values()): continue
                mark_ca_meeting(ev); self.by_id[ev["id"]] = ev; self.changes.append({"kind": "new", "id": ev["id"]}); self.added += 1; n += 1
            return n
        for ev in items:
            if ev["id"] in self.by_id or any(same_event(ev, x) for x in self.by_id.values()): continue
            ev["verified"] = True
            ev.setdefault("review", {})["auto"] = "Read automatically from the official source; not reviewed by a person."
            self.by_id[ev["id"]] = ev; self.changes.append({"kind": "new", "id": ev["id"]}); self.added += 1; n += 1
        return n

    def queue(self, items):
        for ev in items:
            if ev["id"] in self.by_id or ev["id"] in self.pend_ids: continue
            if any(same_event(ev, x) for x in list(self.by_id.values()) + self.pending_doc["pending"]): continue
            self.pending_doc["pending"].append(ev); self.pend_ids.add(ev["id"]); self.queued += 1

    def save(self):
        cutoff = TODAY - dt.timedelta(days=60)
        def keep(e):
            if not e.get("origin", "").startswith("watcher:"): return True
            try: return dt.date.fromisoformat(str(e.get("end") or e["start"])[:10]) >= cutoff
            except ValueError: return True
        kept, _ = dedupe([e for e in self.by_id.values() if keep(e)])
        self.events_doc["events"] = sorted(kept, key=lambda e: str(e["start"]))
        self.pending_doc["pending"], _ = dedupe(self.pending_doc["pending"], against=kept)
        self.events_doc["generated"] = dt.datetime.now(AB).isoformat(timespec="seconds")
        jsave(DATA / "events.json", self.events_doc)
        jsave(DATA / "pending.json", self.pending_doc)
        if self.changes:
            log = jload(DATA / "changes.json", {"changes": []})
            stamp = dt.datetime.now(AB).isoformat(timespec="minutes")
            log["changes"] = (log["changes"] + [dict(c, at=stamp) for c in self.changes])[-500:]
            jsave(DATA / "changes.json", log)

def ai_process(src, text, store, parties):
    """Run the AI reader on page text. Items from official listings (source "trusted": true) publish
    straight away; everything else goes to the review queue. Returns the number of items kept."""
    items = ai_items_to_pending(src, ai_extract(src, text), text, parties)
    return store.accept_ai(src, items)

# ---------------------------------------------------------------- main (stand-alone / server cron)
def sources_path():
    """On the server, sources live on the data disk (admin edits survive redeploys)."""
    d = DATA / "sources.json"
    return d if d.exists() else ROOT / "watcher/sources.json"

def run(only=None, stale_hours=None, lock=None):
    """Read sources (slow, no lock held), then merge and save in one quick locked step."""
    import contextlib
    sources = jload(sources_path(), {})["sources"]
    parties = jload(DATA / "parties.json", {"parties": []})["parties"]
    state = jload(STATE, {})
    report = {"ok": [], "failed": [], "unchanged": []}
    now = dt.datetime.now(AB); results = []
    for src in sources:
        if (only and src["id"] not in only) or src.get("enabled") is False: continue
        st = state.get(src["id"], {})
        if stale_hours and st.get("checked") and now - dt.datetime.fromisoformat(st["checked"]) < dt.timedelta(hours=stale_hours):
            continue  # a PC checked it recently
        _p(f"- {src['id']} ({src['kind']})")
        try:
            r = check_source(src, st.get("hash"))
            items = []
            if r["kind"] == "ai":
                if not (os.environ.get("LTA_FAKE_AI_FILE") or len(os.environ.get("ANTHROPIC_API_KEY", "").strip()) > 20):
                    report["failed"].append({"id": src["id"], "error": "AI reader is off (no key on the server)"})
                    continue  # don't remember this page, so it's read once the key is added
                items = ai_items_to_pending(src, ai_extract(src, r["text"]), r["text"], parties)
            if r["kind"] == "unchanged": report["unchanged"].append(src["id"]); _p("  unchanged since last check")
            results.append((src, r, items)); report["ok"].append(src["id"])
        except Exception as e:
            _p(f"  [failed] {type(e).__name__}: {e}")
            report["failed"].append({"id": src["id"], "error": f"{type(e).__name__}: {e}"})
    with (lock or contextlib.nullcontext()):
        store = Store(); state = jload(STATE, {})
        for src, r, items in results:
            if r["kind"] == "structured": store.merge_structured(r["events"], src["id"])
            elif items: store.accept_ai(src, items)
            state[src["id"]] = {"hash": r.get("hash", state.get(src["id"], {}).get("hash")), "checked": now.isoformat(timespec="minutes"), "by": "server"}
        store.save(); jsave(STATE, state)
    report.update(added=store.added, updated=store.updated, queued=store.queued, checked_at=now.isoformat(timespec="minutes"))
    jsave(DATA / "watch_report.json", report)
    _p(json.dumps({k: v for k, v in report.items() if k != "unchanged"}, indent=1))
    return report

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--fixture-dir")
    ap.add_argument("--stale-hours", type=float, help="skip sources a PC checked within this many hours (server backup mode)")
    a = ap.parse_args()
    if a.fixture_dir: FIXTURES = pathlib.Path(a.fixture_dir)
    run(set(a.only) if a.only else None, a.stale_hours)
