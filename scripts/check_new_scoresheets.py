#!/usr/bin/env python3
"""Discover recent competition finals and analyze them with Who Woulda Won."""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

REPO_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).parent))

from core.analyze import AnalysisError, AnalysisResult, analyze_scoresheet
from core.parsers import danceconvention, eepro, scoring_dance  # noqa: F401 — trigger registration
from core.voting import borda, relative_placement, schulze, sequential_irv  # noqa: F401
from core.parsers.eepro import EeproParser
from core.parsers.base import shorten_division_name
from core.summarize import summarize
from sort_gallery_data import sort_gallery_file

GALLERY_PATH = REPO_ROOT / "public" / "gallery-data.js"

# Record of every scoresheet that has been reviewed (added or rejected), one
# JSON object per line. Discovery skips anything already in here.
LEDGER_PATH = REPO_ROOT / "data" / "gallery-reviewed.jsonl"

# How far back discovery looks by default. Generous enough to catch results
# that are uploaded late; the ledger stops anything being shown twice.
DEFAULT_LOOKBACK_DAYS = 28

# Never reach further back than this by default, even if the gallery is stale.
MAX_DEFAULT_LOOKBACK_DAYS = 120

# A sheet is flagged for lower-rank movement when at least
# MOVEMENT_MIN_COMPETITORS competitors each move at least MOVEMENT_MIN_PLACES
# places between some pair of voting systems.
MOVEMENT_MIN_PLACES = 5
MOVEMENT_MIN_COMPETITORS = 2

LEVEL_ORDER = ["drama", "shakeup", "close_call", "consistent"]

LEVEL_COLORS = {
    "drama":      "\033[31m",   # red
    "shakeup":    "\033[33m",   # yellow (closest to orange)
    "close_call": "\033[93m",   # bright yellow (closest to amber)
    "consistent": "\033[32m",   # green
}
ANSI_RESET = "\033[0m"


def colorize(text: str, level: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"{LEVEL_COLORS.get(level, '')}{text}{ANSI_RESET}"


def bold(text: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[1m{text}{ANSI_RESET}"


def green(text: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[32m{text}{ANSI_RESET}"


def red(text: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[31m{text}{ANSI_RESET}"


def bg_dark_green(text: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[42m{text}{ANSI_RESET}"


def heading(text: str) -> None:
    line = "─" * 60
    print(f"\n{line}\n  {text}\n{line}")

ROUND_KEYWORDS = re.compile(
    r"^(?:Final|Finals|Semifinal|Semifinals|Semi|Semis|"
    r"Quarterfinal|Quarterfinals|Quarter|Quarters|"
    r"Prelim|Prelims|Preliminary|Preliminaries)$",
    re.IGNORECASE,
)

# Matches a parenthesized "( WSDC )" registry tag, e.g. "Novice ( WSDC )".
WSDC_TAG_RE = re.compile(r"\(\s*WSDC\s*\)", re.IGNORECASE)

# Matches a leading "Strictly" / "Strictly Swing" so the level can be moved in
# front (gallery convention: "Strictly Swing Advanced" -> "Advanced Strictly").
STRICTLY_PREFIX_RE = re.compile(r"^strictly(?:\s+swing)?\s+(.+)$", re.IGNORECASE)

# Matches "All-Stars" / "All Stars" so it can be singularized to the gallery's
# "All-Star" convention.
ALL_STARS_RE = re.compile(r"\ball[\s-]?stars\b", re.IGNORECASE)

# Matches "Jack & Jill" / "Jack&Jill" / "Jack and Jill" / "Jack-N-Jill" /
# "Jack'n'Jill" / "J&J" / "JnJ" in any of their common spacing/punctuation forms.
JACK_AND_JILL_RE = re.compile(
    r"\bjack\s*(?:&|\+|and|-?n-?|['’]n['’])\s*jill\b"
    r"|\bj\s*&\s*j\b"
    r"|\bjnj\b",
    re.IGNORECASE,
)

# Level names that can appear in a joint-level division (e.g. "Novice/Intermediate"),
# mapped to their abbreviated display form. Keys are normalized (lowercased, spaces
# and hyphens stripped) so both full names and existing abbreviations match.
LEVEL_ABBREV = {
    "newcomer": "New", "new": "New",
    "novice": "Nov", "nov": "Nov",
    "intermediate": "Int", "int": "Int",
    "advanced": "Adv", "adv": "Adv",
    "allstar": "All★", "all": "All★",
    "sophisticated": "Soph", "soph": "Soph",
    "champions": "Champ", "champ": "Champ",
    "masters": "Mstr", "mstr": "Mstr",
}


def _level_key(s: str) -> str:
    return re.sub(r"[\s-]", "", s).lower()


# Division skill levels ranked highest-first for display ordering. Keys are
# normalized by _level_key, and cover both full names and abbreviations.
DIVISION_LEVEL_RANK = {
    "champions": 100, "champ": 100,
    "allstar": 90, "all": 90,
    "advanced": 80, "adv": 80,
    "intermediate": 70, "int": 70,
    "novice": 60, "nov": 60,
    "newcomer": 50, "new": 50,
    "masters": 40, "mstr": 40,
    "sophisticated": 30, "soph": 30,
}


def division_level_rank(division: str) -> int:
    """Rank a division by skill level, highest first (Champions > All Star >
    Advanced > Intermediate > Novice > Newcomer, then Masters/Sophisticated).
    A joint division ranks just below its highest level, so "Nov/Int" sits
    between Intermediate and Novice. Unrecognized divisions rank last."""
    ranks = []
    for token in re.split(r"[^A-Za-z★]+", division):
        key = _level_key(token.replace("★", ""))
        if key in DIVISION_LEVEL_RANK:
            ranks.append(DIVISION_LEVEL_RANK[key])
    if not ranks:
        return 0
    return max(ranks) - 5 if len(ranks) > 1 else max(ranks)


def abbreviate_joint_level(name: str) -> str:
    """Abbreviate a two-level joint division (e.g. "Novice/Intermediate" or
    "Advanced-All Star") to "Nov/Int" / "Adv/All★" style. Leaves the name
    unchanged if it isn't a recognized two-level combination."""
    for sep in ("/", "-"):
        if sep not in name:
            continue
        parts = [p.strip() for p in name.split(sep)]
        if len(parts) != 2:
            continue
        keys = [_level_key(p) for p in parts]
        if all(k in LEVEL_ABBREV for k in keys):
            return "/".join(LEVEL_ABBREV[k] for k in keys)
    return name


def normalize_division_name(name: str) -> str:
    """Strip "Jack & Jill" (and variants) and "( WSDC )" tags from a division
    name — J&J is the unstated default format, so neither should clutter the
    display — singularize "All-Stars"/"All Stars" to "All-Star", abbreviate
    joint-level divisions (e.g. "Novice/Intermediate" -> "Nov/Int"), and move
    a leading "Strictly [Swing]" after the level (gallery convention:
    "Strictly Swing Advanced" -> "Advanced Strictly")."""
    stripped = JACK_AND_JILL_RE.sub(" ", name)
    stripped = WSDC_TAG_RE.sub(" ", stripped)
    stripped = ALL_STARS_RE.sub("All-Star", stripped)
    stripped = re.sub(r"\s{2,}", " ", stripped)
    stripped = re.sub(r"^[\s\-–—,:|/]+|[\s\-–—,:|/]+$", "", stripped)
    stripped = stripped.strip()
    if not stripped:
        return name
    strictly_m = STRICTLY_PREFIX_RE.match(stripped)
    if strictly_m:
        return f"{abbreviate_joint_level(strictly_m.group(1))} Strictly"
    return abbreviate_joint_level(stripped)


@dataclass
class DiscoveredFinal:
    site: str
    event_name: str
    event_date: date
    event_end_date: date
    division: str
    url: str
    parser_division: str | None = None


@dataclass
class AnalyzedFinal:
    final: DiscoveredFinal
    level: str
    label: str
    sentence: str
    competition_name: str
    analysis: AnalysisResult


# ---------------------------------------------------------------------------
# Ledger (reviewed scoresheets) and gallery helpers
# ---------------------------------------------------------------------------

LedgerKey = tuple[str, str | None]


def ledger_key(url: str, parser_division: str | None) -> LedgerKey:
    """Identity of a scoresheet for ledger and gallery matching. The parser
    division is normalized, because the shortened eepro division name isn't
    stable (e.g. "Jack & Jill Sophisticated" one time, "Sophisticated" the
    next) and hand-written gallery entries vary in the same way."""
    if not parser_division:
        return (url, None)
    return (url, normalize_division_name(parser_division).lower())


def final_key(final: DiscoveredFinal) -> LedgerKey:
    return ledger_key(final.url, final.parser_division)


def load_ledger(path: Path = LEDGER_PATH) -> dict[LedgerKey, dict]:
    """Load the ledger, keyed by (url, parser_division). Later lines win."""
    ledger: dict[LedgerKey, dict] = {}
    if not path.exists():
        return ledger
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}:{lineno}: invalid JSON: {e}") from e
        ledger[ledger_key(record["url"], record.get("parser_division"))] = record
    return ledger


def append_ledger(records: list[dict], path: Path = LEDGER_PATH) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def ledger_record(
    *, url: str, parser_division: str | None, event: str, division: str,
    level: str | None, decision: str, reason: str, reviewed_on: date | None = None,
) -> dict:
    if decision not in ("added", "rejected"):
        raise ValueError(f"decision must be 'added' or 'rejected', not {decision!r}")
    return {
        "url": url,
        "parser_division": parser_division or None,
        "event": event,
        "division": division,
        "level": level,
        "decision": decision,
        "reason": reason,
        "reviewed_on": (reviewed_on or date.today()).isoformat(),
    }


def load_gallery_entries(gallery_path: Path = GALLERY_PATH) -> list[dict]:
    """Parse the entries of gallery-data.js into dicts with keys date, url,
    event, division and parser_division (None if absent)."""
    entries = []
    for item in re.findall(r"\{[^}]+\}", gallery_path.read_text()):
        fields = dict(re.findall(r"(\w+):\s*'((?:[^'\\]|\\.)*)'", item))
        if "url" not in fields:
            continue
        entries.append({
            "date": fields.get("date"),
            "url": fields["url"],
            "event": fields.get("event", "").replace("\\'", "'"),
            "division": fields.get("division", "").replace("\\'", "'"),
            "parser_division": fields.get("parserDivision"),
        })
    return entries


def filter_unreviewed(
    finals: list[DiscoveredFinal],
    ledger: dict[LedgerKey, dict],
    gallery_keys: set[LedgerKey],
) -> list[DiscoveredFinal]:
    """Drop finals already in the ledger or already in the gallery."""
    return [f for f in finals if final_key(f) not in ledger and final_key(f) not in gallery_keys]


def _js_str(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")


def gallery_line(
    *, gallery_date: str, url: str, event: str, division: str,
    parser_division: str | None = None,
) -> str:
    parts = [
        f"date: '{_js_str(gallery_date)}'",
        f"url: '{_js_str(url)}'",
        f"event: '{_js_str(event)}'",
        f"division: '{_js_str(division)}'",
    ]
    if parser_division:
        parts.append(f"parserDivision: '{_js_str(parser_division)}'")
    return "    { " + ", ".join(parts) + " },"


def insert_gallery_lines(lines: list[str], gallery_path: Path = GALLERY_PATH) -> None:
    """Insert entry lines at the top of GALLERY_ITEMS, then sort the file."""
    if not lines:
        return
    content = gallery_path.read_text()
    insert_marker = "const GALLERY_ITEMS = [\n"
    idx = content.find(insert_marker)
    if idx == -1:
        raise ValueError(f"Could not find insertion point in {gallery_path}")
    insert_pos = idx + len(insert_marker)
    insertion = "\n".join(lines) + "\n"
    gallery_path.write_text(content[:insert_pos] + insertion + content[insert_pos:])
    sort_gallery_file(gallery_path)


# ---------------------------------------------------------------------------
# Lower-rank movement
# ---------------------------------------------------------------------------

def max_rank_movements(analysis: AnalysisResult) -> dict[str, int]:
    """For each competitor, the largest difference in place between any two
    voting systems."""
    movements = {}
    for competitor in analysis.scoresheet.competitors:
        places = [p for r in analysis.results if (p := r.get_place(competitor)) is not None]
        movements[competitor] = max(places) - min(places) if places else 0
    return movements


def movement_summary(analysis: AnalysisResult) -> dict:
    movements = max_rank_movements(analysis)
    big_movers = {c: m for c, m in movements.items() if m >= MOVEMENT_MIN_PLACES}
    return {
        "max_movement": max(movements.values(), default=0),
        "big_movers": dict(sorted(big_movers.items(), key=lambda kv: -kv[1])),
        "flagged": len(big_movers) >= MOVEMENT_MIN_COMPETITORS,
    }


def _overlaps(ev_start: date, ev_end: date, w_start: date, w_end: date) -> bool:
    return ev_start <= w_end and ev_end >= w_start


def get_gallery_start_date(gallery_path: Path = GALLERY_PATH) -> date | None:
    """Return the day after the weekend of the newest gallery entry, or None
    if the gallery has no dated entries."""
    try:
        dates = re.findall(r"date:\s*'(\d{4}-\d{2}-\d{2})'", gallery_path.read_text())
        if dates:
            max_date = date.fromisoformat(max(dates))
            # Gallery dates are the Saturday of the event weekend, so advance
            # to Monday to skip the rest of that weekend.
            days_forward = 2 if max_date.weekday() == 5 else 1
            return max_date + timedelta(days=days_forward)
    except Exception:
        pass
    return None


def get_default_start_date(today: date | None = None) -> date:
    """Start of the default discovery window: DEFAULT_LOOKBACK_DAYS ago, or
    earlier if the gallery hasn't been updated since then (so a backlog is
    still covered), but never more than MAX_DEFAULT_LOOKBACK_DAYS ago."""
    today = today or date.today()
    start = today - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    gallery_start = get_gallery_start_date()
    if gallery_start is not None and gallery_start < start:
        start = gallery_start
    return max(start, today - timedelta(days=MAX_DEFAULT_LOOKBACK_DAYS))


# ---------------------------------------------------------------------------
# scoring.dance
# ---------------------------------------------------------------------------

def discover_scoring_dance(
    client: httpx.Client, w_start: date, w_end: date
) -> list[DiscoveredFinal]:
    finals = []
    print("  Fetching scoring.dance/enCA/recent...", end=" ", flush=True)
    try:
        html = client.get("https://scoring.dance/enCA/recent").text
    except Exception as e:
        print(f"FAILED: {e}")
        return finals

    soup = BeautifulSoup(html, "lxml")
    print()

    # Matches "05/29 - 06/01/2026" (range) or "04/05/2026" (single date)
    date_range_re = re.compile(r"(\d{2}/\d{2})\s*[-–]\s*(\d{2}/\d{2})/(\d{4})")
    date_single_re = re.compile(r"(\d{2}/\d{2}/\d{4})")
    event_ids: dict[str, tuple[date, date]] = {}
    seen_ids: set[str] = set()

    for a in soup.find_all("a", href=re.compile(r"/events/\d+")):
        href = a.get("href", "")
        m = re.search(r"/events/(\d+)", href)
        if not m or m.group(1) in seen_ids:
            continue
        event_id = m.group(1)
        seen_ids.add(event_id)

        node = a
        found = False
        for _ in range(5):
            if node is None:
                break
            text = node.get_text(" ", strip=True)
            dm = date_range_re.search(text)
            if dm:
                yr = int(dm.group(3))
                try:
                    ev_start = datetime.strptime(f"{dm.group(1)}/{yr}", "%m/%d/%Y").date()
                    ev_end = datetime.strptime(f"{dm.group(2)}/{yr}", "%m/%d/%Y").date()
                    event_ids[event_id] = (ev_start, ev_end)
                    found = True
                except ValueError:
                    pass
                break
            ds = date_single_re.search(text)
            if ds:
                try:
                    ev_start = ev_end = datetime.strptime(ds.group(1), "%m/%d/%Y").date()
                    event_ids[event_id] = (ev_start, ev_end)
                    found = True
                except ValueError:
                    pass
                break
            node = node.parent
        if not found:
            raw = node.get_text(" ", strip=True)[:80] if node is not None else "(no text found)"
            print(f"  WARNING: could not parse date for scoring.dance event {event_id}: {raw!r} (skipping)")
        elif ev_end < w_start:
            break  # events are reverse-chronological; nothing earlier will be in window

    in_window = [(eid, es, ee) for eid, (es, ee) in event_ids.items()
                 if _overlaps(es, ee, w_start, w_end)]

    if not in_window:
        print(f"  No events in window (checked {len(event_ids)} events on page)")
        return finals

    for event_id, ev_start, ev_end in in_window:
        print(f"  scoring.dance event {event_id} ({ev_start} – {ev_end})", end=" ", flush=True)
        try:
            r = client.get(f"https://scoring.dance/enCA/events/{event_id}/results/")
            r.raise_for_status()
        except Exception as e:
            print(f"FAILED: {e}")
            continue

        rsoup = BeautifulSoup(r.text, "lxml")
        h1 = rsoup.find("h1")
        event_name = re.sub(r"\s+results?$", "", h1.get_text(strip=True), flags=re.IGNORECASE) if h1 else f"Event {event_id}"
        count = 0
        for a in rsoup.find_all("a", href=re.compile(r"/events/\d+/results/\d+\.html")):
            name = a.get_text(strip=True)
            nl = name.lower()
            if "final" not in nl:
                continue
            if any(x in nl for x in ("prelim", "semi", "quarter")):
                continue
            href = a.get("href", "")
            url = f"https://scoring.dance{href}" if href.startswith("/") else href
            division = re.sub(r"\s+finals?$", "", name, flags=re.IGNORECASE).strip()
            division = normalize_division_name(division)
            finals.append(DiscoveredFinal(
                site="scoring.dance",
                event_name=event_name,
                event_date=ev_start,
                event_end_date=ev_end,
                division=division,
                url=url,
            ))
            count += 1
        print(f"→ {event_name}, {count} finals")

    return finals


# ---------------------------------------------------------------------------
# eepro.com
# ---------------------------------------------------------------------------

def discover_eepro(
    client: httpx.Client, w_start: date, w_end: date
) -> list[DiscoveredFinal]:
    finals = []
    eepro_parser = EeproParser()

    for year in sorted({w_start.year, w_end.year}):
        listing_url = f"https://eepro.com/results/{year}/"
        print(f"  Fetching eepro.com/results/{year}/...", end=" ", flush=True)
        try:
            html = client.get(listing_url).text
        except Exception as e:
            print(f"FAILED: {e}")
            continue

        soup = BeautifulSoup(html, "lxml")
        print()
        seen_urls: set[str] = set()

        # Each event is a <li> whose direct text contains the date range
        # and whose nested <ul> contains result type links.
        for li in soup.find_all("li"):
            li_text = li.get_text(" ", strip=True)

            dm = re.search(r"([A-Za-z]+)\s+(\d+)[-–](\d+),?\s*(\d{4})", li_text)
            if dm:
                try:
                    ev_start = datetime.strptime(
                        f"{dm.group(1)} {dm.group(2)} {dm.group(4)}", "%B %d %Y"
                    ).date()
                    ev_end = datetime.strptime(
                        f"{dm.group(1)} {dm.group(3)} {dm.group(4)}", "%B %d %Y"
                    ).date()
                except ValueError:
                    continue
            else:
                dm2 = re.search(r"([A-Za-z]+)\s+(\d+),?\s*(\d{4})", li_text)
                if not dm2:
                    continue
                try:
                    ev_start = ev_end = datetime.strptime(
                        f"{dm2.group(1)} {dm2.group(2)} {dm2.group(3)}", "%B %d %Y"
                    ).date()
                except ValueError:
                    continue

            if not _overlaps(ev_start, ev_end, w_start, w_end):
                continue

            # Extract event name: text before the first date pattern in li_text
            event_name_raw = re.split(r"[A-Za-z]+ \d+[-–]", li_text)[0].strip(" -–")
            event_label = f"eepro.com: {event_name_raw} ({ev_start} – {ev_end})" if event_name_raw else f"eepro.com ({ev_start} – {ev_end})"
            printed_event = False

            for a in li.find_all("a", href=True):
                href = a.get("href", "")
                m = re.search(
                    r"(?:\.\./|/results/)([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+?)(?:\.html)?$",
                    href,
                )
                if not m:
                    continue
                event_slug = m.group(1)
                result_type = m.group(2).lower()
                if not result_type.endswith("finals") or "prelims" in result_type:
                    continue

                result_url = f"https://eepro.com/results/{event_slug}/{m.group(2)}.html"
                if result_url in seen_urls:
                    continue
                seen_urls.add(result_url)

                try:
                    resp = client.get(result_url)
                    if resp.status_code == 404:
                        continue
                    resp.raise_for_status()
                    content = resp.content
                except Exception:
                    continue

                division_names = eepro_parser.get_division_names(content)
                rsoup = BeautifulSoup(content.decode("utf-8", errors="replace"), "lxml")
                h2 = rsoup.find("h2")
                event_name = h2.get_text(strip=True) if h2 else event_slug

                if not printed_event:
                    print(f"  {event_label}")
                    printed_event = True

                if not division_names:
                    finals.append(DiscoveredFinal(
                        site="eepro.com",
                        event_name=event_name,
                        event_date=ev_start,
                        event_end_date=ev_end,
                        division="",
                        url=result_url,
                    ))
                else:
                    for div_name in division_names:
                        short_name = shorten_division_name(div_name, division_names)
                        finals.append(DiscoveredFinal(
                            site="eepro.com",
                            event_name=event_name,
                            event_date=ev_start,
                            event_end_date=ev_end,
                            division=normalize_division_name(short_name),
                            url=result_url,
                            parser_division=short_name,
                        ))

    return finals


# ---------------------------------------------------------------------------
# danceconvention.net
# ---------------------------------------------------------------------------

def _decode_nuxt(text: str) -> str:
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)


def _parse_mdy(s: str) -> date | None:
    try:
        parts = s.strip().split("/")
        if len(parts) == 3:
            m, d, y = int(parts[0]), int(parts[1]), int(parts[2])
            return date(2000 + y if y < 100 else y, m, d)
    except (ValueError, IndexError):
        pass
    return None


def discover_danceconvention(
    client: httpx.Client, w_start: date, w_end: date
) -> list[DiscoveredFinal]:
    finals = []

    for year in sorted({w_start.year, w_end.year}):
        archive_url = f"https://danceconvention.net/eventdirector/en/eventsarchive/{year}"
        print(f"  Fetching danceconvention.net archive ({year})...", end=" ", flush=True)
        try:
            resp = client.get(archive_url)
            resp.raise_for_status()
        except Exception as e:
            print(f"FAILED: {e}")
            continue

        blob = _decode_nuxt(resp.text)
        ep_re = re.compile(r"/eventdirector/en/eventpage/(\d+)-([^\"]+)")

        events: dict[str, tuple[str, str, date, date]] = {}
        for m in ep_re.finditer(blob):
            event_id, slug = m.group(1), m.group(2)
            if event_id in events:
                continue

            # Look backwards for event name and dates
            ctx = blob[max(0, m.start() - 600) : m.start()]

            # Narrow to text after the most recent occurrence of this event_id
            id_pos = ctx.rfind(f",{event_id},")
            if id_pos == -1:
                id_pos = 0
            relevant = ctx[id_pos:]

            ev_start = ev_end = None
            raw_date_str = None
            dr = re.search(r'"(\d{1,2}/\d{1,2}/\d{2,4})-(\d{1,2}/\d{1,2}/\d{2,4})"', relevant)
            if dr:
                raw_date_str = dr.group(0)
                ev_start = _parse_mdy(dr.group(1))
                ev_end = _parse_mdy(dr.group(2))
            else:
                sd = re.search(r'"(\d{1,2}/\d{1,2}/\d{2,4})"', relevant)
                if sd:
                    raw_date_str = sd.group(0)
                    ev_start = ev_end = _parse_mdy(sd.group(1))

            if ev_start is None:
                date_info = f" (found date string: {raw_date_str})" if raw_date_str else " (no date string found)"
                print(f"  WARNING: could not parse date for danceconvention.net event {event_id} (slug: {slug}){date_info}, skipping", file=sys.stderr)
                continue

            name_m = re.search(rf",{event_id},\"([^\"]+)\"", ctx)
            event_name = name_m.group(1) if name_m else f"Event {event_id}"
            events[event_id] = (event_name, slug, ev_start, ev_end)

        qualifying = [
            (eid, name, slug, es, ee)
            for eid, (name, slug, es, ee) in events.items()
            if _overlaps(es, ee, w_start, w_end)
        ]
        print(f"found {len(events)} events, {len(qualifying)} in window")

        for event_id, event_name, slug, ev_start, ev_end in qualifying:
            results_url = (
                f"https://danceconvention.net/eventdirector/en/"
                f"eventpage/{event_id}-{slug}/results"
            )
            print(f"  danceconvention.net: {event_name} ({ev_start} – {ev_end})...", end=" ", flush=True)
            try:
                resp = client.get(results_url)
                resp.raise_for_status()
            except Exception as e:
                print(f"FAILED: {e}")
                continue

            rblob = _decode_nuxt(resp.text)

            # Division entries have TWO numbers before the roundscores URL:
            # {div_id},"Division Name",{pdf_id},"/eventdirector/en/roundscores/{pdf_id}.pdf"
            div_re = re.compile(
                r'\d+,"([^"]+)",(\d+),"/eventdirector/en/roundscores/\d+\.pdf"'
            )
            count = 0
            for m in div_re.finditer(rblob):
                division_name, pdf_id = m.group(1), m.group(2)
                if ROUND_KEYWORDS.match(division_name.strip()):
                    continue
                finals.append(DiscoveredFinal(
                    site="danceconvention.net",
                    event_name=event_name,
                    event_date=ev_start,
                    event_end_date=ev_end,
                    division=normalize_division_name(division_name),
                    url=f"https://danceconvention.net/eventdirector/en/roundscores/{pdf_id}.pdf",
                ))
                count += 1
            print(f"{count} finals")

    return finals


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def analyze_finals(
    finals: list[DiscoveredFinal], client: httpx.Client,
    failures: list[dict] | None = None,
) -> list[AnalyzedFinal]:
    """Analyze each final. Finals that can't be analyzed are skipped, and
    recorded in `failures` (if given) as dicts with the final's details and
    the error."""
    analyzed = []
    for i, final in enumerate(finals, 1):
        div = final.division or "(single division)"
        print(f"  [{i}/{len(finals)}] {final.event_name} — {div}", end=" ", flush=True)
        try:
            content = client.get(final.url).content
            result = analyze_scoresheet(final.url, content, division=final.parser_division)
            s = summarize(result)
            analyzed.append(AnalyzedFinal(
                final=final,
                level=s["level"],
                label=s["label"],
                sentence=s["sentence"],
                competition_name=result.scoresheet.competition_name,
                analysis=result,
            ))
            print(f"→ {colorize(s['label'], s['level'])}")
        except Exception as e:
            kind = "skip" if isinstance(e, AnalysisError) else "error"
            print(f"→ {kind} ({e})" if kind == "skip" else f"→ error: {e}")
            if failures is not None:
                failures.append({
                    "event_name": final.event_name,
                    "division": final.division,
                    "url": final.url,
                    "parser_division": final.parser_division,
                    "error": f"{type(e).__name__}: {e}",
                })
    return analyzed


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _gallery_date(ev_start: date, ev_end: date) -> date:
    """Return the Saturday of the event weekend, or ev_end for non-weekend events."""
    for i in range((ev_end - ev_start).days + 1):
        d = ev_start + timedelta(days=i)
        if d.weekday() == 5:  # Saturday
            return d
    return ev_end


def _event_sort_key(a: "AnalyzedFinal") -> tuple:
    """Sort key placing the most recent events first, regardless of site."""
    f = a.final
    return (-f.event_end_date.toordinal(), -f.event_date.toordinal(), f.event_name, f.site,
            -division_level_rank(f.division), f.division)


def _event_key(a: "AnalyzedFinal") -> tuple:
    """Identity of the event an entry belongs to."""
    return (a.final.site, a.final.event_name, a.final.event_date, a.final.event_end_date)


def group_by_event(entries: list["AnalyzedFinal"]) -> list[list["AnalyzedFinal"]]:
    """Group entries by event, events in reverse chronological order and the
    entries within each event most-dramatic first, then by descending division
    level — so the shortlist for a two-per-event pick reads top-down."""
    groups: dict[tuple, list[AnalyzedFinal]] = {}
    for a in sorted(entries, key=_event_sort_key):
        groups.setdefault(_event_key(a), []).append(a)
    for group in groups.values():
        group.sort(key=lambda a: (
            LEVEL_ORDER.index(a.level) if a.level in LEVEL_ORDER else len(LEVEL_ORDER),
            -division_level_rank(a.final.division),
            a.final.division,
        ))
    return list(groups.values())


def print_report(analyzed: list[AnalyzedFinal]) -> None:
    by_level: dict[str, list[AnalyzedFinal]] = {lvl: [] for lvl in LEVEL_ORDER}
    for a in analyzed:
        by_level.get(a.level, by_level["consistent"]).append(a)

    for level in LEVEL_ORDER:
        entries = sorted(by_level[level], key=_event_sort_key)
        if not entries:
            continue
        heading(bold(colorize(entries[0].label, level)))
        for a in entries:
            div = a.final.division or "(single division)"
            dates = f"{a.final.event_date} – {a.final.event_end_date}"
            line = f"{a.final.event_name} — {div}  [{a.final.site}, {dates}]"
            print(f"  {colorize(line, level)}")


SYSTEM_ABBREVS = {
    "Borda Count": "Bor",
    "Relative Placement": "RP",
    "Schulze Method": "Sch",
    "Sequential IRV": "IRV",
}


def print_comparison_table(analysis: AnalysisResult) -> None:
    print(comparison_table(analysis, color=sys.stdout.isatty()))


def comparison_table(analysis: AnalysisResult, color: bool = False) -> str:
    """Render a table of each competitor's place under each system, RP first.
    With color, firsts are highlighted and places better/worse than RP are
    green/red."""
    # Put RP first, matching the app's default column order
    rp_idx_orig = next((i for i, r in enumerate(analysis.results) if r.system_name == "Relative Placement"), None)
    if rp_idx_orig is not None:
        rp = analysis.results[rp_idx_orig]
        others = [r for i, r in enumerate(analysis.results) if i != rp_idx_orig]
        systems = [rp] + others
    else:
        systems = analysis.results
    rp_idx = 0 if rp_idx_orig is not None else None

    abbrevs = [SYSTEM_ABBREVS.get(r.system_name, r.system_name[:3]) for r in systems]

    rp = systems[rp_idx] if rp_idx is not None else systems[0] if systems else None
    competitors = sorted(
        analysis.scoresheet.competitors,
        key=lambda c: (rp.get_place(c) or 999) if rp else 0,
    )
    first_names = [
        " & ".join(part.split()[0] for part in re.split(r'\s+(?:&|and)\s+', c, flags=re.IGNORECASE) if part)
        for c in competitors
    ]

    name_w = max(len(n) for n in first_names)
    col_ws = [max(len(a), 3) for a in abbrevs]

    def hline(l, m, r):
        return "  " + l + m.join("─" * (w + 2) for w in [name_w] + col_ws) + r

    def data_row(first_name, competitor):
        rp_place = systems[rp_idx].get_place(competitor) if rp_idx is not None else None
        cells = [f" {first_name:<{name_w}} "]
        for i, (r, w) in enumerate(zip(systems, col_ws)):
            p = r.get_place(competitor)
            padded = f"{p:>{w}}" if p is not None else f"{'?':>{w}}"
            if p == 1:
                padded = bg_dark_green(padded) if color else padded
            elif i != rp_idx and p is not None and rp_place is not None:
                if p < rp_place:
                    padded = green(padded) if color else padded
                elif p > rp_place:
                    padded = red(padded) if color else padded
            cells.append(f" {padded} ")
        return "  │" + "│".join(cells) + "│"

    def header_row():
        cells = [f" {'Name':<{name_w}} "] + [f" {a:>{w}} " for a, w in zip(abbrevs, col_ws)]
        return "  │" + "│".join(cells) + "│"

    rows = [hline("┌", "┬", "┐"), header_row(), hline("├", "┼", "┤")]
    rows += [data_row(first_name, competitor) for first_name, competitor in zip(first_names, competitors)]
    rows.append(hline("└", "┴", "┘"))
    return "\n".join(rows) + "\n"


def is_candidate(a: AnalyzedFinal) -> bool:
    """Whether a result is worth considering for the gallery: any disagreement
    about the winner, or big movement further down the rankings."""
    return (a.level in ("close_call", "shakeup", "drama")
            or movement_summary(a.analysis)["flagged"])


def whowouldawon_url(final: DiscoveredFinal) -> str:
    url = f"https://www.whowouldawon.dance/?url={quote(final.url, safe='')}"
    if final.parser_division:
        url += f"&division={quote(final.parser_division, safe='')}"
    return url


def _movement_note(a: AnalyzedFinal) -> str | None:
    m = movement_summary(a.analysis)
    if not m["flagged"]:
        return None
    movers = ", ".join(f"{name} ({places})" for name, places in m["big_movers"].items())
    return f"Big movement lower down: {movers}"


def prompt_and_output_gallery(
    analyzed: list[AnalyzedFinal], ledger_path: Path | None = LEDGER_PATH,
) -> None:
    """Interactively review candidates, then write confirmed ones to the
    gallery. Decisions are recorded in the ledger unless ledger_path is None."""
    candidates = [a for a in analyzed if is_candidate(a)]
    if not candidates:
        print("\nNo Close Call, Shakeup, Drama or big-movement results to review.")
        return

    confirmed: list[AnalyzedFinal] = []
    rejected: list[AnalyzedFinal] = []
    heading(bold("GALLERY REVIEW — Close Call, Shakeup, Drama & big movement"))

    quit_review = False
    for group in group_by_event(candidates):
        f0 = group[0].final
        if len(group) > 1:
            dates = f"{f0.event_date} – {f0.event_end_date}"
            print(f"\n  {bold(f0.event_name)}  [{f0.site}, {dates}] — "
                  f"{len(group)} results up for review:")
            for a in group:
                div = a.final.division or "(single division)"
                print(f"    {colorize(f'{a.label:<12} {div}', a.level)}")

        for a in group:
            div = a.final.division or "(single division)"
            print(f"\n  {bold(colorize(f'{a.label}  —  {a.final.event_name} — {div}', a.level))}")
            print(f"  {a.sentence}")
            note = _movement_note(a)
            if note:
                print(f"  {note}")
            print(f"  {whowouldawon_url(a.final)}")
            print()
            print_comparison_table(a.analysis)
            try:
                ans = input("  Add to gallery? (y/n/q): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                quit_review = True
                break
            if ans == "q":
                quit_review = True
                break
            if ans == "y":
                confirmed.append(a)
            elif ans == "n":
                rejected.append(a)
        if quit_review:
            break

    added: list[AnalyzedFinal] = []
    if confirmed:
        new_lines = [
            gallery_line(
                gallery_date=_gallery_date(a.final.event_date, a.final.event_end_date).isoformat(),
                url=a.final.url,
                event=a.final.event_name,
                division=a.final.division,
                parser_division=a.final.parser_division,
            )
            for a in confirmed
        ]
        heading(bold("INSERTING INTO gallery-data.js"))
        print()
        for line in new_lines:
            print(line)
        print()
        try:
            ans = input("  Write these entries to gallery-data.js? (y/n): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            ans = "n"
        if ans == "y":
            try:
                insert_gallery_lines(new_lines)
            except ValueError as e:
                print(f"ERROR: {e}")
            else:
                added = confirmed
                print(f"  Done — inserted and sorted {len(new_lines)} entr{'y' if len(new_lines) == 1 else 'ies'}.")
        else:
            print("Skipped.")
    else:
        print("\nNothing confirmed.")

    if ledger_path is not None:
        records = [
            ledger_record(url=a.final.url, parser_division=a.final.parser_division,
                          event=a.final.event_name, division=a.final.division,
                          level=a.level, decision=decision, reason="")
            for decision, group in (("added", added), ("rejected", rejected))
            for a in group
        ]
        append_ledger(records, ledger_path)
        if records:
            print(f"  Recorded {len(records)} decision(s) in {ledger_path.relative_to(REPO_ROOT)}.")


# ---------------------------------------------------------------------------
# Non-interactive modes: --json, --apply, --bootstrap-ledger
# ---------------------------------------------------------------------------

def candidate_dict(a: AnalyzedFinal, cid: str) -> dict:
    f, an = a.final, a.analysis
    return {
        "id": cid,
        "site": f.site,
        "event_name": f.event_name,
        "event_start": f.event_date.isoformat(),
        "event_end": f.event_end_date.isoformat(),
        "gallery_date": _gallery_date(f.event_date, f.event_end_date).isoformat(),
        "division": f.division,
        "parser_division": f.parser_division,
        "url": f.url,
        "ww_url": whowouldawon_url(f),
        "competition_name": a.competition_name,
        "level": a.level,
        "label": a.label,
        "sentence": a.sentence,
        "num_judges": an.scoresheet.num_judges,
        "num_competitors": an.scoresheet.num_competitors,
        "winners_by_system": {
            r.system_name: sorted(p.name for p in r.final_ranking if p.rank == 1)
            for r in an.results
        },
        "rp_is_odd_one_out": a.level == "shakeup",
        "is_strictly": "strictly" in f.division.lower(),
        "division_rank": division_level_rank(f.division),
        "rank_movement": movement_summary(an),
        "comparison_table": comparison_table(an),
    }


def build_candidates_report(
    analyzed: list[AnalyzedFinal], failures: list[dict], *,
    w_start: date, w_end: date, num_discovered: int, num_already_reviewed: int,
) -> dict:
    candidates = [a for a in analyzed if is_candidate(a)]
    ordered = [a for group in group_by_event(candidates) for a in group]
    return {
        "generated_on": date.today().isoformat(),
        "window": {"start": w_start.isoformat(), "end": w_end.isoformat()},
        "counts": {
            "discovered": num_discovered,
            "already_reviewed": num_already_reviewed,
            "analyzed": len(analyzed),
            "failed": len(failures),
            "candidates": len(ordered),
        },
        "candidates": [candidate_dict(a, f"c{i}") for i, a in enumerate(ordered, 1)],
        "failures": failures,
    }


REQUIRED_DECISION_FIELDS = ("url", "event", "division", "decision", "reason")


def apply_decisions(
    decisions: list[dict], *,
    gallery_path: Path = GALLERY_PATH, ledger_path: Path = LEDGER_PATH,
    reviewed_on: date | None = None,
) -> tuple[int, int]:
    """Apply review decisions: add the 'added' ones to the gallery (sorted)
    and record every decision in the ledger. Validates everything before
    writing anything. Returns (num_added, num_rejected)."""
    gallery_keys = {ledger_key(e["url"], e["parser_division"]) for e in load_gallery_entries(gallery_path)}
    seen: set[LedgerKey] = set()
    errors = []
    for i, d in enumerate(decisions):
        label = f"decision {i} ({d.get('event', '?')} — {d.get('division', '?')})"
        missing = [k for k in REQUIRED_DECISION_FIELDS if k not in d]
        if missing:
            errors.append(f"{label}: missing {', '.join(missing)}")
            continue
        if d["decision"] not in ("added", "rejected"):
            errors.append(f"{label}: decision must be 'added' or 'rejected'")
        key = ledger_key(d["url"], d.get("parser_division"))
        if key in seen:
            errors.append(f"{label}: duplicate of an earlier decision")
        seen.add(key)
        if d["decision"] == "added":
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.get("gallery_date") or ""):
                errors.append(f"{label}: 'added' needs gallery_date (YYYY-MM-DD)")
            if key in gallery_keys:
                errors.append(f"{label}: already in the gallery")
    if errors:
        raise ValueError("Invalid decisions:\n  " + "\n  ".join(errors))

    added = [d for d in decisions if d["decision"] == "added"]
    insert_gallery_lines([
        gallery_line(gallery_date=d["gallery_date"], url=d["url"], event=d["event"],
                     division=d["division"], parser_division=d.get("parser_division"))
        for d in added
    ], gallery_path)
    append_ledger([
        ledger_record(url=d["url"], parser_division=d.get("parser_division"),
                      event=d["event"], division=d["division"], level=d.get("level"),
                      decision=d["decision"], reason=d["reason"], reviewed_on=reviewed_on)
        for d in decisions
    ], ledger_path)
    return len(added), len(decisions) - len(added)


def bootstrap_ledger(
    finals: list[DiscoveredFinal], cutoff: date, *,
    gallery_path: Path = GALLERY_PATH, ledger_path: Path = LEDGER_PATH,
) -> tuple[int, int]:
    """Seed the ledger: every gallery entry as 'added', and every discovered
    final that ended before `cutoff` (i.e. was in a window you've already
    reviewed by hand) and isn't in the gallery as 'rejected'. Entries already
    in the ledger are left alone. Returns (num_added, num_rejected)."""
    ledger = load_ledger(ledger_path)
    gallery = load_gallery_entries(gallery_path)
    gallery_keys = {ledger_key(e["url"], e["parser_division"]) for e in gallery}

    records = []
    for e in gallery:
        key = ledger_key(e["url"], e["parser_division"])
        if key in ledger:
            continue
        ledger[key] = {}
        records.append(ledger_record(
            url=e["url"], parser_division=e["parser_division"], event=e["event"],
            division=e["division"], level=None, decision="added",
            reason="pre-ledger: already in gallery"))
    num_added = len(records)

    for f in finals:
        key = final_key(f)
        if f.event_end_date >= cutoff or key in ledger or key in gallery_keys:
            continue
        ledger[key] = {}
        records.append(ledger_record(
            url=f.url, parser_division=f.parser_division, event=f.event_name,
            division=f.division, level=None, decision="rejected",
            reason="pre-ledger: reviewed by hand, not added"))

    append_ledger(records, ledger_path)
    return num_added, len(records) - num_added


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Discover recent competition finals and analyze them."
    )
    ap.add_argument(
        "--start",
        type=date.fromisoformat,
        default=None,
        help=f"Start date YYYY-MM-DD (default: {DEFAULT_LOOKBACK_DAYS} days ago, or "
             "earlier if the gallery is older than that)",
    )
    ap.add_argument(
        "--end",
        type=date.fromisoformat,
        default=date.today(),
        help="End date YYYY-MM-DD (default: today)",
    )
    ap.add_argument(
        "--site",
        choices=["scoring.dance", "eepro", "danceconvention"],
        action="append",
        dest="sites",
        help="Only check this site (repeatable; default: all)",
    )
    ap.add_argument(
        "--json", metavar="PATH", type=Path,
        help="Don't prompt; write candidates to PATH as JSON",
    )
    ap.add_argument(
        "--apply", metavar="PATH", type=Path,
        help="Apply a JSON list of decisions to the gallery and ledger, then exit "
             "(no discovery)",
    )
    ap.add_argument(
        "--bootstrap-ledger", action="store_true",
        help="Seed the ledger from the gallery and from finals before the newest "
             "gallery weekend, then exit",
    )
    ap.add_argument(
        "--no-ledger", action="store_true",
        help="Don't skip or record reviewed scoresheets (e.g. for backtesting)",
    )
    args = ap.parse_args()

    if args.apply:
        decisions = json.loads(args.apply.read_text())
        try:
            num_added, num_rejected = apply_decisions(decisions)
        except ValueError as e:
            sys.exit(f"ERROR: {e}")
        print(f"Added {num_added} gallery entr{'y' if num_added == 1 else 'ies'}; "
              f"recorded {num_added + num_rejected} decision(s) in "
              f"{LEDGER_PATH.relative_to(REPO_ROOT)}.")
        return

    w_start = args.start or get_default_start_date()
    w_end = args.end
    sites = set(args.sites or ["scoring.dance", "eepro", "danceconvention"])

    print(f"Date window: {w_start} to {w_end}\n")

    all_finals: list[DiscoveredFinal] = []

    with httpx.Client(timeout=30, follow_redirects=True) as client:
        if "scoring.dance" in sites:
            print("scoring.dance:")
            all_finals.extend(discover_scoring_dance(client, w_start, w_end))
        if "eepro" in sites:
            print("eepro.com:")
            all_finals.extend(discover_eepro(client, w_start, w_end))
        if "danceconvention" in sites:
            print("danceconvention.net:")
            all_finals.extend(discover_danceconvention(client, w_start, w_end))

        if args.bootstrap_ledger:
            cutoff = get_gallery_start_date()
            if cutoff is None:
                sys.exit("ERROR: gallery has no dated entries to bootstrap from")
            num_added, num_rejected = bootstrap_ledger(all_finals, cutoff)
            print(f"\nBootstrapped ledger: {num_added} added (from gallery), "
                  f"{num_rejected} rejected (finals ending before {cutoff}).")
            return

        num_discovered = len(all_finals)
        num_already_reviewed = 0
        if not args.no_ledger:
            gallery_keys = {ledger_key(e["url"], e["parser_division"]) for e in load_gallery_entries()}
            all_finals = filter_unreviewed(all_finals, load_ledger(), gallery_keys)
            num_already_reviewed = num_discovered - len(all_finals)
            if num_already_reviewed:
                print(f"\nSkipping {num_already_reviewed} already-reviewed finals.")

        failures: list[dict] = []
        if all_finals:
            print(f"\nDiscovered {len(all_finals)} finals to check. Analyzing...\n")
            analyzed = analyze_finals(all_finals, client, failures)
        else:
            print("\nNo new finals discovered. Try --start / --end to adjust the window.")
            analyzed = []

    if args.json:
        report = build_candidates_report(
            analyzed, failures, w_start=w_start, w_end=w_end,
            num_discovered=num_discovered, num_already_reviewed=num_already_reviewed,
        )
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        print(f"\nWrote {report['counts']['candidates']} candidate(s) to {args.json}.")
        return

    if not analyzed:
        return
    print_report(analyzed)
    prompt_and_output_gallery(analyzed, ledger_path=None if args.no_ledger else LEDGER_PATH)


if __name__ == "__main__":
    main()
