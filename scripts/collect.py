#!/usr/bin/env python3
"""Collect ATIS text for the airports in airports.json and write data/atis.json.

Sources
  faa      FAA D-ATIS via datis.clowd.io (US airports)
  hkcad    Hong Kong Civil Aviation Department public ATIS page (VHHH)
  atisguru atis.guru, D-ATIS collected from ACARS (only updated when some
           aircraft requests the ATIS, so it can be hours or days old)

The issue time of every ATIS is taken from the HHMMZ written in the text
itself, never from the time a site says it received it.

Standard library only. Unofficial, not for operational use.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AIRPORTS = ROOT / "airports.json"
DATA = Path(os.environ.get("ATIS_DATA_DIR") or ROOT / "data")  # the data branch checkout in Actions
LATEST = DATA / "atis.json"
STATUS = DATA / "status.json"  # written every run, so the app can tell the collector is alive
NOTIFY = ROOT / "notify.json"  # default alert airports, used until the app sends a choice
NOTIFY_LIVE = DATA / "notify.json"  # the choice in force; the app shows it and changes it via ntfy
NTFY_SERVER = os.environ.get("NTFY_SERVER") or "https://ntfy.sh"
WEBAPP_URL = "https://shpdragonfly-bit.github.io/atis-board/"
HISTORY = DATA / "history"
EXTRA = DATA / "extra.json"    # airports outside airports.json, for the flight view
FLIGHT = DATA / "flight.json"  # the airports of the pilot's flight, sent from the app via ntfy
FLIGHT_KEEP = timedelta(hours=36)
FLIGHT_MAX = 8                 # airports per request
FLIGHT_TOTAL = 24              # airports collected at once, newest requests first
FLIGHT_EVERY = timedelta(minutes=30)
FLIGHT_RETRY_EMPTY = timedelta(hours=3)  # atis.guru had nothing for it last time
# Public ntfy topic the app sends flight airports to, so no device setup is needed.
# Only 4-letter codes are taken from it and the number collected is capped, so a
# stranger posting to it can at most make the collector read a few more airports.
FLIGHT_TOPIC = "atis-board-flight-7dfc90fe"
# Airports the app has Korean names for (likely alternates): METAR and TAF are kept for
# them in extra.json even before anyone asks, so the flight view shows weather at once.
NAMES_FILE = ROOT / "docs" / "names.json"
HISTORY_KEEP = 300          # entries kept per airport
REFRESH_EVEN_IF_SAME_MIN = 60  # rewrite unchanged data at most this often
STATE = ROOT / ".state" / "checked.json"  # last check per airport; kept in the Actions cache
TIER_MINUTES = {1: 10, 2: 30, 3: 60}      # how often each tier is fetched
DUE_SLACK = timedelta(minutes=3)           # runs start a little irregularly
# Adaptive skip: an airport whose ATIS is issued on a long cycle (hourly at Korean
# domestic airports, for example) is not fetched again until its next ATIS is due,
# as learned from the gaps between ATIS letters in its history. At least one check
# every BACKSTOP stays, to catch an unscheduled ATIS (runway change, special).
ADAPT_MIN_CYCLE = 45                       # minutes; shorter cycles are fetched by tier only
ADAPT_EARLY = timedelta(minutes=10)        # start checking this long before the next ATIS is due
ADAPT_BACKSTOP = timedelta(minutes=30)
TAF_EVERY = timedelta(minutes=30)          # TAFs change every 6 hours or on amendment
USER_AGENT = "atis-board/1.0 (personal, low-frequency; +https://github.com/shpdragonfly-bit/atis-board)"


# ---------------------------------------------------------------- helpers

def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", errors="replace")


def clean_lines(text: str) -> str:
    text = text.replace("\r", "\n").replace("\t", " ")
    lines = [re.sub(r" {2,}", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def html_to_lines(page: str) -> list[str]:
    page = re.sub(r"(?is)<(script|style|svg)\b.*?</\1>", " ", page)
    page = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h\d|li|td|pre)>", "\n", page)
    page = re.sub(r"<[^>]+>", " ", page)
    return [ln for ln in clean_lines(html.unescape(page)).split("\n")]


def issue_time(text: str, ref: datetime) -> datetime | None:
    """Latest datetime matching the HHMM(Z) in the text that is not after ref (+5 min)."""
    t = " ".join(text.upper().split())
    m = (re.search(r"\b([01]\d|2[0-3])([0-5]\d)Z\b", t)
         or re.search(r"\bTIME ([01]\d|2[0-3])([0-5]\d)\b", t))
    if not m:
        return None
    dt = ref.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0)
    if dt > ref + timedelta(minutes=5):
        dt -= timedelta(days=1)
    return dt


def info_letter(text: str) -> str | None:
    t = " ".join(text.upper().split())
    m = (re.search(r"\bATIS (?:INFO(?:RMATION)? )?([A-Z])\b", t)
         or re.search(r"\bINFO(?:RMATION)? ([A-Z])\b", t))
    return m.group(1) if m else None


def kind_of(text: str, fallback: str = "ATIS") -> str:
    head = " ".join(text.upper().split())[:60]
    if re.search(r"\b(ARR|ARRIVAL)\b", head):
        return "ARR"
    if re.search(r"\b(DEP|DEPARTURE)\b", head):
        return "DEP"
    return fallback


def record(kind: str, text: str, ref: datetime, **extra) -> dict:
    text = clean_lines(text)
    rec = {"type": kind, "letter": info_letter(text), "issued": iso(issue_time(text, ref)), "text": text}
    rec.update({k: v for k, v in extra.items() if v})
    return rec


# ---------------------------------------------------------------- sources

FAA_ALL_URL = "https://datis.clowd.io/api/all"
_faa_cache: dict | None = None


def _faa_items(data) -> list[dict]:
    if isinstance(data, dict):
        return [] if data.get("error") else [data]
    return [d for d in data if isinstance(d, dict)]


def src_faa(icao: str, now: datetime) -> tuple[list[dict], str]:
    """US D-ATIS. All airports come from one /api/all call per run."""
    global _faa_cache
    if _faa_cache is None:
        _faa_cache = {}
        for item in _faa_items(json.loads(get(FAA_ALL_URL, timeout=30))):
            _faa_cache.setdefault(str(item.get("airport", "")).upper(), []).append(item)
    items = _faa_cache.get(icao)
    url = f"https://datis.clowd.io/api/{icao}"
    if items is None:  # not in the bulk list; ask for this one airport
        items = _faa_items(json.loads(get(url)))
    return faa_records(items, now), url


def faa_records(items: list[dict], now: datetime) -> list[dict]:
    out = []
    for item in items:
        text = item.get("datis") or ""
        if not text:
            continue
        kind = {"arr": "ARR", "dep": "DEP"}.get(str(item.get("type", "")).lower(), "ATIS")
        out.append(record(kind, text, now))
    return out


_GURU_CARD = re.compile(
    r'<h5 class="card-title"[^>]*>\s*(Arrival|Departure|Combined)?\s*ATIS\s*</h5>\s*'
    r"<h6([^>]*)>([^<]*)</h6>\s*"
    r'<div class="atis">(.*?)</div>',
    re.S,
)


def src_atisguru(icao: str, now: datetime) -> tuple[list[dict], str]:
    url = f"https://atis.guru/atis/{icao}"
    page = get(url)
    out = []
    for label, attrs, received, body in _GURU_CARD.findall(page):
        text = html.unescape(body)
        recv = None
        m = re.match(r"\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC", received)
        if m:
            recv = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        by = re.search(r'title="([^"]*)"', attrs)
        kind = {"Arrival": "ARR", "Departure": "DEP"}.get(label or "", kind_of(text))
        # atis.guru's received time can be wrong, so use whichever is earlier as reference
        ref = min(recv, now) if recv else now
        out.append(record(kind, text, ref,
                          received=iso(recv),
                          requestedBy=html.unescape(by.group(1)).replace("Requested by ", "").strip() if by else None))
    return out, url


def src_hkcad(icao: str, now: datetime) -> tuple[list[dict], str]:
    url = "https://atis.cad.gov.hk/ATIS/ATISweb/atis.php"
    lines = html_to_lines(get(url))
    out, cur = [], None
    stop = re.compile(r"^(Remarks|ARRIVAL|DEPARTURE)\b", re.I)
    for ln in lines:
        if re.match(r"^VHHH (ARR|DEP)\w* ATIS\b", ln, re.I):
            cur = [ln]
            out.append(cur)
        elif cur is not None:
            if stop.match(ln):
                cur = None
            else:
                cur.append(ln)
    return [record(kind_of(b[0]), "\n".join(b), now) for b in out], url


METAR_URL = "https://aviationweather.gov/api/data/metar?format=json&ids="


def _awc_time(v) -> datetime | None:
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, timezone.utc)
    if isinstance(v, str) and v:
        try:
            t = datetime.fromisoformat(v.replace("Z", "+00:00").replace(" ", "T"))
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


TAF_URL = "https://aviationweather.gov/api/data/taf?format=json&ids="


def fetch_tafs(icaos: list[str]) -> dict[str, dict]:
    """Latest TAF per airport from the NOAA Aviation Weather Center, in batches."""
    out: dict[str, dict] = {}
    for i in range(0, len(icaos), 25):
        batch = icaos[i:i + 25]
        try:
            rows = json.loads(get(TAF_URL + ",".join(batch), timeout=30) or "[]")
        except Exception as e:
            print(f"TAF batch {batch[0]}..: {e}", file=sys.stderr)
            continue
        for r in rows if isinstance(rows, list) else []:
            icao = str(r.get("icaoId") or "").upper()
            raw = " ".join(str(r.get("rawTAF") or "").split())
            if not icao or not raw:
                continue
            t = _awc_time(r.get("issueTime"))
            prev = out.get(icao)
            if prev is None or (t and (prev["issued"] or "") < iso(t)):
                out[icao] = {"raw": raw, "issued": iso(t),
                             "validFrom": iso(_awc_time(r.get("validTimeFrom"))),
                             "validTo": iso(_awc_time(r.get("validTimeTo")))}
    return out


def fetch_metars(icaos: list[str], now: datetime) -> dict[str, dict]:
    """Latest METAR per airport from the NOAA Aviation Weather Center, in batches."""
    out: dict[str, dict] = {}
    for i in range(0, len(icaos), 25):
        batch = icaos[i:i + 25]
        try:
            rows = json.loads(get(METAR_URL + ",".join(batch), timeout=30) or "[]")
        except Exception as e:
            print(f"METAR batch {batch[0]}..: {e}", file=sys.stderr)
            continue
        for r in rows if isinstance(rows, list) else []:
            icao = str(r.get("icaoId") or r.get("station_id") or "").upper()
            raw = (r.get("rawOb") or r.get("raw_text") or "").strip()
            if not icao or not raw:
                continue
            t = None
            if isinstance(r.get("obsTime"), (int, float)):
                t = datetime.fromtimestamp(r["obsTime"], timezone.utc)
            elif r.get("reportTime"):
                try:
                    t = datetime.fromisoformat(str(r["reportTime"]).replace("Z", "+00:00").replace(" ", "T"))
                    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
                except ValueError:
                    t = None
            if t is None:  # fall back to the DDHHMMZ group in the report
                m = re.search(r"\b(\d{2})(\d{2})(\d{2})Z\b", raw)
                if m:
                    try:
                        t = now.replace(day=int(m.group(1)), hour=int(m.group(2)), minute=int(m.group(3)), second=0)
                        if t > now + timedelta(hours=1):
                            t = (t.replace(day=1) - timedelta(days=1)).replace(day=int(m.group(1)))
                    except ValueError:
                        t = None
            prev = out.get(icao)
            if prev is None or (t and prev["time"] and iso(t) > prev["time"]):
                out[icao] = {"raw": raw, "time": iso(t) if t else None}
    return out


SOURCES = {"faa": src_faa, "atisguru": src_atisguru, "hkcad": src_hkcad}
SOURCE_NAMES = {
    "faa": "FAA D-ATIS (datis.clowd.io)",
    "atisguru": "ACARS 수집 D-ATIS (atis.guru)",
    "hkcad": "홍콩 민항처 공식 ATIS",
}


# ---------------------------------------------------------------- main

def content_hash(airports: dict) -> str:
    slim = {k: [[(a["type"], a["text"]) for a in v.get("atis", [])], (v.get("metar") or {}).get("raw"),
                (v.get("taf") or {}).get("raw")]
            for k, v in airports.items()}
    return hashlib.sha256(json.dumps(slim, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _issued(a: dict) -> datetime | None:
    try:
        return datetime.strptime(a["issued"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None


def tidy(icao: str, items: list[dict], prev_items: list[dict], combined: bool, now: datetime) -> list[dict]:
    """Final ATIS list for an airport.

    combined: the airport broadcasts one ATIS for arrivals and departures (NAV CANADA
    airports). A "DEP" request there returns the same broadcast, so all items become one
    "ATIS" and only the newest is kept.

    Sources sometimes surface an older ATIS again (atis.guru shows whatever was received
    last). An item never replaces a newer one of the same type that we already had,
    either in the previous data or in the last 6 hours of history.
    """
    def norm(lst):
        out = []
        for a in lst:
            a = dict(a)
            if combined:
                a["type"] = "ATIS"
            out.append(a)
        return out

    candidates = norm(items) + norm(prev_items)
    try:
        hist = json.loads((HISTORY / f"{icao}.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        hist = []
    for h in hist[-40:]:
        seen = _issued({"issued": h.get("firstSeen")})
        if seen and now - seen <= timedelta(hours=6):
            candidates += norm([{k: h[k] for k in ("type", "letter", "issued", "text") if k in h}])
    fresh_types = {a["type"] for a in norm(items)}
    best: dict[str, dict] = {}
    for a in candidates:
        t = a["type"]
        if t not in fresh_types:  # a type the source no longer shows is dropped
            continue
        cur = best.get(t)
        ai, ci = _issued(a), _issued(cur) if cur else None
        if cur is None or (ai and (ci is None or ai > ci)):
            best[t] = a
    order = {"ARR": 0, "DEP": 1, "ATIS": 2}
    return sorted(best.values(), key=lambda a: order.get(a["type"], 3))


def atis_cycle(icao: str) -> float | None:
    """Typical minutes between ATIS issues, from the letter steps in the history."""
    try:
        hist = json.loads((HISTORY / f"{icao}.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    per = []
    for t in {h.get("type") for h in hist}:
        es = sorted((h for h in hist if h.get("type") == t and h.get("letter") and _issued(h)),
                    key=lambda h: h["issued"])
        for x, y in zip(es, es[1:]):
            steps = (ord(y["letter"][0]) - ord(x["letter"][0])) % 26
            mins = (_issued(y) - _issued(x)).total_seconds() / 60
            if 0 < steps <= 6 and 0 < mins < 600:
                per.append(mins / steps)
    if len(per) < 10:
        return None
    per.sort()
    return per[len(per) // 2]


def next_atis_not_due(icao: str, prev: dict | None, last: datetime, now: datetime) -> bool:
    """True when no new ATIS can be expected yet, so this fetch can be skipped."""
    if not prev or not prev.get("atis") or now - last >= ADAPT_BACKSTOP:
        return False
    cycle = atis_cycle(icao)
    if not cycle or cycle < ADAPT_MIN_CYCLE:
        return False
    # a type the source has not refreshed for hours (a departure ATIS nobody requests) is ignored
    live = [_issued(a) for a in prev["atis"] if _issued(a) and now - _issued(a) < timedelta(hours=6)]
    if not live:
        return False
    return all(now < issued + timedelta(minutes=cycle) - ADAPT_EARLY for issued in live)


def update_history(icao: str, items: list[dict], now: datetime) -> None:
    path = HISTORY / f"{icao}.json"
    try:
        hist = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        hist = []
    seen = {(h["type"], h["text"]) for h in hist}
    added = False
    for a in items:
        if (a["type"], a["text"]) not in seen:
            hist.append({"type": a["type"], "letter": a.get("letter"), "issued": a.get("issued"),
                         "text": a["text"], "firstSeen": iso(now)})
            added = True
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(hist[-HISTORY_KEEP:], ensure_ascii=False, indent=1) + "\n")


_settings_msgs: list[dict] | None = None


def settings_messages() -> list[dict]:
    """Messages the app published to the ntfy topic "<NTFY_TOPIC>-settings" (read once per run)."""
    global _settings_msgs
    if _settings_msgs is not None:
        return _settings_msgs
    _settings_msgs = []
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return _settings_msgs
    try:
        for ln in get(f"{NTFY_SERVER}/{topic}-settings/json?poll=1&since=all", timeout=20).splitlines():
            ev = json.loads(ln)
            if ev.get("event") != "message":
                continue
            try:
                body = json.loads(ev.get("message") or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(body, dict):
                body.setdefault("ts", ev.get("time") or 0)
                _settings_msgs.append(body)
    except Exception as e:
        print(f"settings not read: {e}", file=sys.stderr)
    return _settings_msgs


def _public_flight_messages() -> list[dict]:
    out = []
    try:
        for ln in get(f"{NTFY_SERVER}/{FLIGHT_TOPIC}/json?poll=1&since=36h", timeout=20).splitlines():
            ev = json.loads(ln)
            if ev.get("event") != "message":
                continue
            try:
                body = json.loads(ev.get("message") or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(body, dict):
                body["ts"] = int(ev.get("time") or 0)  # the server's time, not the sender's
                body.setdefault("kind", "flight")
                out.append(body)
    except Exception as e:
        print(f"flight requests not read: {e}", file=sys.stderr)
    return out


def flight_codes(now: datetime) -> list[str]:
    """Airports of recent flights sent by the app's flight view (public topic, or the
    owner's settings topic), each kept 36 hours, newest requests first."""
    try:
        reqs = json.loads(FLIGHT.read_text()).get("requests", [])
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        reqs = []
    seen = {(r["ts"], tuple(r["codes"])) for r in reqs}
    for body in settings_messages() + _public_flight_messages():
        if body.get("kind") != "flight" or not isinstance(body.get("codes"), list):
            continue
        codes = [str(c).upper() for c in body["codes"] if re.fullmatch(r"[A-Za-z]{4}", str(c))][:FLIGHT_MAX]
        key = (int(body.get("ts") or 0), tuple(codes))
        if codes and key not in seen:
            seen.add(key)
            reqs.append({"codes": codes, "ts": key[0]})
            print(f"flight airports requested: {codes}")
    cutoff = now.timestamp() - FLIGHT_KEEP.total_seconds()
    reqs = sorted((r for r in reqs if r["ts"] > cutoff), key=lambda r: -r["ts"])
    DATA.mkdir(exist_ok=True)
    text = json.dumps({"requests": reqs}) + "\n"
    if not FLIGHT.exists() or FLIGHT.read_text() != text:
        FLIGHT.write_text(text)
    out: list[str] = []
    for r in reqs:
        for c in r["codes"]:
            if c not in out:
                out.append(c)
    return out[:FLIGHT_TOTAL]


def collect_extra(cfg_ids: set, checked: dict, now: datetime, metar_due: bool, taf_due: bool) -> None:
    """data/extra.json: every US D-ATIS airport not in airports.json, plus the pilot's
    flight airports (atis.guru, every 30 minutes, for 36 hours after the app sent them)."""
    try:
        old = json.loads(EXTRA.read_text()).get("airports", {})
    except (FileNotFoundError, json.JSONDecodeError):
        old = {}
    out: dict = {}
    if _faa_cache:
        for icao, raw in _faa_cache.items():
            if icao in cfg_ids or not re.fullmatch(r"[A-Z]{4}", icao):
                continue
            items = tidy(icao, faa_records(raw, now), (old.get(icao) or {}).get("atis", []), False, now)
            out[icao] = {"source": "faa", "sourceName": SOURCE_NAMES["faa"], "checkedAt": iso(now), "atis": items}
    else:  # FAA not read this round; keep what we had
        out.update({k: v for k, v in old.items() if v.get("source") == "faa"})
    for icao in flight_codes(now):
        if icao in cfg_ids or icao in out:
            continue
        prev = old.get(icao) or {}
        if re.fullmatch(r"K[A-Z]{3}", icao):
            # a US airport without FAA D-ATIS has no text ATIS anywhere; weather only
            out[icao] = {"source": "none", "flight": True, "atis": [],
                         "note": "이 공항은 문자 ATIS(D-ATIS)를 제공하지 않습니다. 음성 ATIS로 확인하세요."}
            if prev.get("metar"): out[icao]["metar"] = prev["metar"]
            if prev.get("taf"): out[icao]["taf"] = prev["taf"]
            continue
        last = checked.get(icao + "#extra")
        wait = FLIGHT_RETRY_EMPTY if prev and not prev.get("atis") else FLIGHT_EVERY
        if last and now - datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) \
                < wait - DUE_SLACK:
            out[icao] = prev
            continue
        time.sleep(2)
        entry = {"source": "atisguru", "sourceName": SOURCE_NAMES["atisguru"], "flight": True}
        try:
            raw, url = src_atisguru(icao, now)
            entry.update({"sourceUrl": url, "checkedAt": iso(now),
                          "atis": tidy(icao, raw, prev.get("atis", []), False, now)})
            if not entry["atis"]:
                entry["note"] = "현재 제공되는 ATIS 문자가 없습니다."
        except Exception as e:
            entry.update({k: prev[k] for k in ("sourceUrl", "checkedAt", "atis") if k in prev})
            entry["error"] = f"{type(e).__name__}: {e}"[:200]
        checked[icao + "#extra"] = iso(now)
        out[icao] = entry
        print(f"[{icao}] flight airport: {len(entry.get('atis', []))} ATIS")
    try:
        named = json.loads(NAMES_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        named = {}
    for icao in named:
        if icao not in cfg_ids and icao not in out and re.fullmatch(r"[A-Z]{4}", icao):
            out[icao] = {"source": "wx", "atis": []}  # weather only until the app asks for it
    ids = sorted(out)
    metars = fetch_metars(ids, now) if ids and metar_due else {}
    tafs = fetch_tafs(ids) if ids and taf_due else {}
    for icao in ids:
        o = old.get(icao) or {}
        for key, new in (("metar", metars), ("taf", tafs)):
            if icao in new:
                out[icao][key] = new[icao]
            elif o.get(key) and out[icao] is not o:
                out[icao][key] = o[key]
    if content_hash(out) != content_hash(old) or not EXTRA.exists():
        DATA.mkdir(exist_ok=True)
        EXTRA.write_text(json.dumps({"generatedAt": iso(now), "airports": out}, ensure_ascii=False,
                                    separators=(",", ":")) + "\n")
    print(f"extra airports: {len(out)}")


def alert_settings(now: datetime) -> dict:
    """The alert airports in force.

    The app cannot write to this repository, so it publishes the pilot's choice
    to the ntfy topic "<NTFY_TOPIC>-settings". Each run reads the newest such
    message and keeps it in the data branch (ntfy only holds messages ~12 h).
    """
    try:
        current = json.loads(NOTIFY_LIVE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        try:
            current = {"airports": json.loads(NOTIFY.read_text()).get("airports", {}), "updated": 0}
        except (FileNotFoundError, json.JSONDecodeError):
            current = {"airports": {}, "updated": 0}
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    for body in settings_messages():
        ts = int(body.get("ts") or 0)
        if body.get("kind", "alerts") == "alerts" and ts > int(current.get("updated") or 0) \
                and isinstance(body.get("airports"), dict):
            current = {"airports": {str(k).upper(): [str(t).upper() for t in v]
                                    for k, v in body["airports"].items() if isinstance(v, list)},
                       "updated": ts}
            print(f"alert settings updated from app: {sorted(current['airports'])}")
    current["enabled"] = bool(topic)
    current["checkedAt"] = iso(now)
    return current


def send_alerts(airports: dict, old_airports: dict, now: datetime, settings: dict) -> int:
    """Push a phone alert through ntfy for every new ATIS at the airports in notify.json.

    The ntfy topic is a secret (NTFY_TOPIC), because anyone who knows it can read
    and send messages on it. Without it, nothing is sent.
    """
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return 0
    wanted = {str(k).upper(): [t.upper() for t in v] if isinstance(v, list) else ["ARR", "DEP", "ATIS"]
              for k, v in (settings.get("airports") or {}).items()}
    sent = 0
    for icao, types in wanted.items():
        new, prev = airports.get(icao), old_airports.get(icao)
        if not new or not prev:  # never alert on the first run for an airport
            continue
        seen = {(a["type"], a["text"]) for a in prev.get("atis", [])}
        for a in new.get("atis", []):
            if a["type"] not in types or (a["type"], a["text"]) in seen:
                continue
            issued = a.get("issued")
            if issued:
                age = now - datetime.strptime(issued, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                if age > timedelta(minutes=90):  # a late, already-outdated report
                    continue
            kind = {"ARR": "도착", "DEP": "출발"}.get(a["type"], "통합")
            hhmm = issued[11:13] + issued[14:16] + "Z" if issued else ""
            body = {
                "topic": topic,
                "title": f"{icao} {kind} ATIS {a.get('letter') or '?'} {hhmm}".strip(),
                "message": a["text"][:3500],
                "tags": ["airplane"],
                "click": f"{WEBAPP_URL}#{icao}",
            }
            try:
                req = urllib.request.Request(NTFY_SERVER, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
                urllib.request.urlopen(req, timeout=15).read()
                sent += 1
            except Exception as e:
                print(f"[{icao}] alert failed: {e}", file=sys.stderr)
    return sent


def main() -> int:
    now = now_utc()
    airports_cfg = json.loads(AIRPORTS.read_text())
    try:
        old = json.loads(LATEST.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        old = {"airports": {}}

    try:
        checked = json.loads(STATE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        checked = {}
    force = "--all" in sys.argv

    airports: dict = {}
    failures = attempted = 0
    last_host = None
    for cfg in airports_cfg:
        icao, source = cfg["icao"], cfg["source"]
        tier = int(cfg.get("tier", 3))
        entry = {"name": cfg.get("name"), "iata": cfg.get("iata"), "region": cfg.get("region"),
                 "combined": bool(cfg.get("combined")),
                 "tier": tier, "source": source, "sourceName": SOURCE_NAMES[source],
                 "phone": cfg.get("phone", []), "links": cfg.get("links", [])}
        prev = old.get("airports", {}).get(icao)
        last = checked.get(icao) or (prev or {}).get("checkedAt")
        last_t = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if last else None
        due = force or prev is None or not last_t or \
            now - last_t >= timedelta(minutes=TIER_MINUTES.get(tier, 60)) - DUE_SLACK
        if due and not force and last_t and source == "atisguru" and next_atis_not_due(icao, prev, last_t, now):
            due = False
            print(f"[{icao}] next ATIS not due yet, skipped")
        if not due:
            keep = {k: prev[k] for k in ("sourceUrl", "checkedAt", "atis", "note", "error", "errorAt", "metar", "taf") if k in prev}
            entry.update(keep)
            airports[icao] = entry
            continue
        if last_host == source == "atisguru":
            time.sleep(2)  # be gentle with the volunteer-run site
        last_host = source
        attempted += 1
        try:
            raw_items, url = SOURCES[source](icao, now)
            items = tidy(icao, raw_items, (prev or {}).get("atis", []), bool(cfg.get("combined")), now)
            entry.update({"sourceUrl": url, "checkedAt": iso(now), "atis": items})
            checked[icao] = iso(now)
            if not items:
                entry["note"] = "현재 제공되는 ATIS 문자가 없습니다."
        except Exception as e:  # keep the last good data on failure
            failures += 1
            prev = prev or {}
            entry.update({"sourceUrl": prev.get("sourceUrl"), "checkedAt": prev.get("checkedAt"),
                          "atis": prev.get("atis", []), "error": f"{type(e).__name__}: {e}"[:200],
                          "errorAt": iso(now)})
            print(f"[{icao}] {source} failed: {e}", file=sys.stderr)
        airports[icao] = entry
        update_history(icao, entry["atis"], now)
        print(f"[{icao}] {len(entry['atis'])} ATIS" + (" (error, kept previous)" if "error" in entry else ""))

    metars = fetch_metars([c["icao"] for c in airports_cfg], now)
    for icao, entry in airports.items():
        if icao in metars:
            entry["metar"] = metars[icao]
        elif (old.get("airports", {}).get(icao) or {}).get("metar"):
            entry["metar"] = old["airports"][icao]["metar"]
    print(f"METAR for {len(metars)} airports")
    last_taf = checked.get("#taf")
    taf_due = force or not last_taf or now - datetime.strptime(last_taf, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc) >= TAF_EVERY - DUE_SLACK
    tafs = fetch_tafs([c["icao"] for c in airports_cfg]) if taf_due else {}
    if tafs:
        checked["#taf"] = iso(now)
    for icao, entry in airports.items():
        old_taf = (old.get("airports", {}).get(icao) or {}).get("taf")
        if icao in tafs:
            entry["taf"] = tafs[icao]
        elif old_taf and (not old_taf.get("validTo") or old_taf["validTo"] > iso(now)):
            entry["taf"] = old_taf  # keep until it expires
    if taf_due:
        print(f"TAF for {len(tafs)} airports")
    try:
        collect_extra({c["icao"] for c in airports_cfg}, checked, now, True, taf_due)
    except Exception as e:
        print(f"extra airports failed: {e}", file=sys.stderr)
    settings = alert_settings(now)
    print(f"alerts sent: {send_alerts(airports, old.get('airports', {}), now, settings)}"
          + ("" if settings["enabled"] else " (NTFY_TOPIC secret not set)"))

    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(checked, indent=1) + "\n")
    print(f"fetched {attempted} of {len(airports_cfg)} airports this run")

    changed = content_hash(airports) != content_hash(old.get("airports", {}))
    stale = True
    if old.get("generatedAt"):
        prev = datetime.strptime(old["generatedAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        stale = now - prev >= timedelta(minutes=REFRESH_EVEN_IF_SAME_MIN)
    errors_changed = {k for k, v in airports.items() if "error" in v} != \
                     {k for k, v in old.get("airports", {}).items() if "error" in v}

    if changed or stale or errors_changed:
        DATA.mkdir(exist_ok=True)
        LATEST.write_text(json.dumps({
            "generatedAt": iso(now),
            "disclaimer": "비공식 정보입니다. 운항에는 공식 ATIS(주파수·ACARS)로 확인하세요.",
            "airports": airports,
        }, ensure_ascii=False, indent=1) + "\n")
        print("atis.json written", "(content changed)" if changed else "(refresh)")
    else:
        print("no change; atis.json left as is")
    DATA.mkdir(exist_ok=True)
    saved = dict(settings); saved.pop("checkedAt", None)
    try:
        before = json.loads(NOTIFY_LIVE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        before = None
    if before != saved:  # only rewrite (and commit) when the choice changes
        NOTIFY_LIVE.write_text(json.dumps(saved, ensure_ascii=False, indent=1) + "\n")
    STATUS.write_text(json.dumps({"lastRun": iso(now), "fetched": attempted, "failures": failures,
                                  "metar": len(metars), "taf": len(tafs) if taf_due else None}) + "\n")
    return 0 if attempted == 0 or failures < attempted else 1


if __name__ == "__main__":
    sys.exit(main())
