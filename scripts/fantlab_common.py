#!/usr/bin/env python3
"""Shared FantLab helpers for the time-aware-rating skill.

Used by both scripts in this skill:

- ``time_aware_rating.py`` — rank a user's series by last-book rating x
  recency, from a ratings snapshot.
- ``find_similar.py`` — ad-hoc "find books similar to book X", from a seed
  work's "Похожие произведения" (similar works) list and, when a logged-in
  session is available, its genre classifier tags.

Everything here is standard library only. No user is hard-coded: the input
is a ratings snapshot file, and work pages are public FantLab pages.

What the site actually serves (probed 2026-11-28, browser user-agent):

- A work page ``https://fantlab.ru/workNNNNNN`` (a plain fetch returns 404,
  a browser user-agent returns 200) carries author, title, work type
  (роман / цикл / ...), language, the cycle link (``цикл <a
  href='/workNNNNNN'>…</a>``), and per-book average ratings as
  ``<span id="m_NNNNNNN">avg (votes)</span>``. A cycle page has no average
  of its own; its member books each have one.
- ``https://fantlab.ru/workNNNNNN/analogs`` returns a JSON list of the
  "Похожие произведения" (similar works), each with work id, author, title,
  a cycle flag (``name_show_im`` == "цикл"), and average rating as
  ``work_marks_sum`` / ``work_markcount``. Works with no similar list get
  ``[]``.
- The genre classifier block (``div#workclassif``,
  "Жанрово-тематический классификатор": genres, general characteristics,
  setting, time period, plot devices, linearity, reader age) is NOT in the
  page an anonymous fetch receives, and ``GET /workclassifNNNNNN`` returns
  404 without a logged-in session. Classifier tags therefore need a
  FantLab login cookie (``--cookie`` or the ``FANTLAB_COOKIE`` environment
  variable); without one, tag overlap is unavailable and the scripts say so
  instead of pretending the work has no tags. Only 10 of 2,335 rated works on a test account
  are classified at all, so tags are a bonus, never the base.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from html import unescape
from pathlib import Path

HOME = Path.home()
DEFAULT_SNAPSHOTS = HOME / "workspace" / "fantlab-backup" / "snapshots"
DEFAULT_CACHE = (
    HOME / "workspace" / "goals" / "completed-books-weekly-check"
    / "hidden_files" / "triton-cycle-cache.json"
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
FETCH_DELAY = 0.5  # seconds between page fetches; be gentle with the site

CYCLE_RE = re.compile(r"цикл\s+<a href='/work(\d+)'>([^<]+)</a>")
AUTHOR_RE = re.compile(r'itemprop="author"[^>]*>([^<]+)</a>')
TITLE_RE = re.compile(r'<span itemprop="name">([^<]+)</span>')
# The work type sits in the <p> right after the title heading.
TYPE_RE = re.compile(
    r'<span itemprop="name">[^<]*</span>\s*</h2>\s*<p[^>]*>([^<]+)</p>')
AVG_SPAN_RE = re.compile(r'id="m_(\d+)"[^>]*>([\d.,]+)\s*\((\d+)\)<')
BYGENRE_RE = re.compile(r"<a href='/bygenre\?wg\d+=on'[^>]*>([^<]+)</a>")

# Classifier sections, in the order FantLab shows them. Keys are the short
# names the scripts use; labels are the exact Russian headings.
CLASSIF_SECTIONS = [
    ("Жанры/поджанры", "genres"),
    ("Общие характеристики", "characteristics"),
    ("Место действия", "setting"),
    ("Время действия", "time"),
    ("Сюжетные ходы", "plot"),
    ("Линейность сюжета", "linearity"),
    ("Возраст читателя", "age"),
]

# Config defaults: ranking coefficients plus similar-books weights.
CONFIG_DEFAULTS = {
    "coef_1mo": 10, "coef_6mo": 3, "coef_1yr": 1,
    "coef_2yr": 0.8, "coef_3yr": 0.6, "coef_5yr": 0.5,
    "min_score": 6, "period_years": 5,
    "weight_plot": 3, "weight_time": 2, "weight_setting": 1,
    "weight_genre": 1, "weight_characteristics": 1, "similar_base": 2,
}
CONFIG_KNOWN = {
    "coef_1mo": "number", "coef_6mo": "number", "coef_1yr": "number",
    "coef_2yr": "number", "coef_3yr": "number", "coef_5yr": "number",
    "min_score": int, "period_years": int,
    "weight_plot": "number", "weight_time": "number",
    "weight_setting": "number", "weight_genre": "number",
    "weight_characteristics": "number", "similar_base": "number",
}


def fail(message, code=2):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


def parse_date(text, what):
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        fail(f"bad {what} date {text!r}; expected YYYY-MM-DD")


def years_ago(ref, years):
    try:
        return ref.replace(year=ref.year - years)
    except ValueError:  # 29 February
        return ref.replace(year=ref.year - years, day=28)


def parse_config(path):
    """Read the flat `key: value` config file (no YAML library needed).

    Lines are `key: value` with an optional `# comment`. Blank lines,
    full-line comments, and `[section]` headers are ignored. Values parse
    as int, then float, else stay strings. Only the keys this skill knows
    are kept; unknown keys fail, so a typo is caught instead of ignored.
    """
    cfg = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        fail(f"cannot read config {path}: {exc}")
    for lineno, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line or (line.startswith("[") and line.endswith("]")):
            continue
        if ":" not in line:
            fail(f"config {path}:{lineno}: expected 'key: value', got {raw!r}")
        key, value = (part.strip() for part in line.split(":", 1))
        if key not in CONFIG_KNOWN:
            fail(f"config {path}:{lineno}: unknown key {key!r}")
        cast = CONFIG_KNOWN[key]
        if cast == "number":
            try:
                cfg[key] = int(value)
            except ValueError:
                try:
                    cfg[key] = float(value)
                except ValueError:
                    fail(f"config {path}:{lineno}: bad value {value!r} for {key}")
        else:
            try:
                cfg[key] = cast(value)
            except ValueError:
                fail(f"config {path}:{lineno}: bad value {value!r} for {key}")
    for key, default in CONFIG_DEFAULTS.items():
        cfg.setdefault(key, default)
    return cfg


def latest_snapshot_dir():
    if not DEFAULT_SNAPSHOTS.is_dir():
        return None
    dated = [d for d in DEFAULT_SNAPSHOTS.iterdir()
             if d.is_dir() and (d / "ratings.json").is_file()]
    return max(dated, key=lambda d: d.name) if dated else None


def load_json(path, what):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        fail(f"cannot read {what} {path}: {exc}")
    except json.JSONDecodeError as exc:
        fail(f"bad JSON in {what} {path}: {exc}")


def load_cache(path):
    if Path(path).is_file():
        data = load_json(path, "work-page cache")
        return data if isinstance(data, dict) else {}
    return {}


def save_cache(path, cache):
    Path(path).write_text(
        json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True),
        encoding="utf-8")


def cookie_value(explicit):
    """FantLab login cookie: --cookie wins, else FANTLAB_COOKIE.

    The value is the raw Cookie header (e.g. "PHPSESSID=...; ...") taken
    from a logged-in browser session. It is sent only to fantlab.ru, never
    written to any file, and never printed.
    """
    if explicit:
        return explicit
    return os.environ.get("FANTLAB_COOKIE") or None


def fetch_url(url, cookie=None):
    """GET a FantLab URL with a browser user-agent.

    Returns (status, body_text). Raises RuntimeError on blocks/errors so
    the caller can stop cleanly. A 404 is returned as (404, "") — the site
    answers 404 for unknown works and for the classifier fragment without
    a logged-in session, and both are data, not a crash.
    """
    headers = {"User-Agent": USER_AGENT}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return 404, ""
        raise RuntimeError(f"HTTP {exc.code} fetching {url}")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot fetch {url}: {exc}")


def norm_tag(tag):
    """Normalize a classifier tag for comparison.

    Lowercase, drop parenthetical qualifiers (so "Путешественники
    (попаданцы) (в прошлое)" matches "Путешественники (попаданцы)"), and
    collapse whitespace. The full text is kept for display; only the
    normalized form is compared.
    """
    text = re.sub(r"\([^)]*\)", " ", tag.lower())
    return re.sub(r"\s+", " ", text).strip()


def parse_work_page(html, work_id):
    """Parse a fetched work page into a work record.

    Returns {"work_id", "authors", "title", "type", "cycle", "avg",
    "votes", "member_avgs"}; any field may be None when the page does not
    carry it. "cycle" is {"cycle_work_id", "cycle_name"} or None. "avg" is
    the work's own average rating; a cycle page has none of its own, so
    "member_avgs" lists its member books' (work_id, avg, votes) instead.
    """
    record = {"work_id": work_id, "authors": None, "title": None,
              "type": None, "cycle": None, "avg": None, "votes": None,
              "member_avgs": []}
    match = AUTHOR_RE.search(html)
    if match:
        # The first author link on the page is a submenu back-link whose
        # text starts with a "◂" entity (&#9668;); drop it.
        author = unescape(match.group(1)).strip().lstrip("◄").strip()
        record["authors"] = author
    match = TITLE_RE.search(html)
    if match:
        record["title"] = unescape(match.group(1)).strip()
    match = TYPE_RE.search(html)
    if match:
        record["type"] = unescape(match.group(1)).strip()
    match = CYCLE_RE.search(html)
    if match:
        record["cycle"] = {"cycle_work_id": int(match.group(1)),
                           "cycle_name": unescape(match.group(2)).strip()}
    for wid, avg, votes in AVG_SPAN_RE.findall(html):
        avg = float(avg.replace(",", "."))
        if int(wid) == work_id:
            record["avg"] = avg
            record["votes"] = int(votes)
        else:
            record["member_avgs"].append(
                {"work_id": int(wid), "avg": avg, "votes": int(votes)})
    return record


def fetch_work_page(work_id, cookie=None):
    """Fetch one work page and parse it. Raises RuntimeError on blocks."""
    url = f"https://fantlab.ru/work{work_id}"
    status, html = fetch_url(url, cookie)
    if status == 404:
        return 404, None
    return status, parse_work_page(html, work_id)


def fetch_analogs(work_id, cookie=None):
    """Fetch the "Похожие произведения" (similar works) JSON list.

    Returns a list of {"work_id", "authors", "title", "is_cycle", "avg",
    "votes", "year"} in page order, or [] when the work has no similar
    list. Raises RuntimeError on blocks/errors.
    """
    url = f"https://fantlab.ru/work{work_id}/analogs"
    status, body = fetch_url(url, cookie)
    if status == 404:
        return []
    try:
        raw = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"bad JSON from {url}: {exc}")
    if not isinstance(raw, list):
        raise RuntimeError(f"unexpected analogs payload from {url}")
    out = []
    for entry in raw:
        votes = entry.get("work_markcount") or 0
        total = entry.get("work_marks_sum")
        avg = None
        if votes:
            try:
                avg = float(total) / votes
            except (TypeError, ValueError):
                avg = None
        authors = " / ".join(
            name for name in (
                entry.get("autor1_rusname") or entry.get("autor1_name"),
                entry.get("autor2_rusname") or entry.get("autor2_name"),
                entry.get("autor3_rusname") or entry.get("autor3_name"),
            ) if name)
        title = entry.get("rusname") or entry.get("name") or ""
        out.append({
            "work_id": entry.get("work_id"),
            "authors": authors or None,
            "title": title,
            "is_cycle": (entry.get("name_show_im") == "цикл"),
            "avg": avg,
            "votes": votes,
            "year": entry.get("year"),
        })
    return out


def parse_classif_fragment(html):
    """Parse a /workclassifNNNNNN fragment into {section_key: [tags]}.

    The fragment lists the classifier sections in order, each followed by
    its tags as links to /bygenre?wgNN=on. Each tag is attributed to the
    last section heading seen before it; tags before any heading go under
    "unknown". Returns {} when the fragment carries no tags.
    """
    labels = [(label, key) for label, key in CLASSIF_SECTIONS]
    positions = []
    for label, key in labels:
        start = 0
        while True:
            at = html.find(label, start)
            if at < 0:
                break
            positions.append((at, key))
            start = at + len(label)
    positions.sort()
    sections = {}
    for match in BYGENRE_RE.finditer(html):
        key = "unknown"
        for at, section_key in positions:
            if at < match.start():
                key = section_key
            else:
                break
        tag = match.group(1).strip()
        if tag:
            sections.setdefault(key, []).append(tag)
    return sections


def fetch_classif(work_id, cookie):
    """Fetch a work's classifier fragment (needs a logged-in session).

    Returns (True, sections) on success, (False, {}) when the fragment is
    unavailable — 404 without a session, or no tags in the fragment (the
    work is unclassified). Raises RuntimeError on blocks/errors.
    """
    if not cookie:
        return False, {}
    url = f"https://fantlab.ru/workclassif{work_id}?1"
    status, html = fetch_url(url, cookie)
    if status == 404 or not html:
        return False, {}
    sections = parse_classif_fragment(html)
    return bool(sections), sections


def refresh_cache_entries(cache, work_ids, cookie, cache_path,
                          need_pages=True, need_tags=False):
    """Fetch work pages (and, with a cookie, classifier fragments) for ids
    missing that data. Saves as it goes. Returns the number fetched, or -1
    when the site blocked or errored (cache saved as far as it got).

    Cache entries are additive: {"status", "authors", "title", "type",
    "cycle", "avg", "votes", "tags" (sections dict or None), "genres"
    (flat tag list, for the ranking script's substring filter)}.
    """
    todo = []
    for wid in work_ids:
        entry = cache.get(str(wid))
        if entry is None:
            todo.append(wid)
            continue
        if need_pages and (entry.get("status") != 200
                           or "authors" not in entry):
            # Entries written before author/title/type/avg were cached
            # get backfilled on the next refresh.
            todo.append(wid)
        elif need_tags and ("tags" not in entry
                            or (cookie and entry.get("tags") is None)):
            # Tags recorded as None without a login get retried once a
            # cookie is available.
            todo.append(wid)
    if not todo:
        return 0
    done = 0
    try:
        for wid in todo:
            try:
                status, record = fetch_work_page(wid, cookie)
            except RuntimeError as exc:
                print(f"stopped refreshing: {exc}", file=sys.stderr)
                save_cache(cache_path, cache)
                return -1
            entry = cache.get(str(wid), {})
            entry["status"] = status
            if record is not None:
                for key in ("authors", "title", "type", "cycle",
                            "avg", "votes"):
                    entry[key] = record.get(key)
            if need_tags:
                try:
                    ok, sections = fetch_classif(wid, cookie)
                except RuntimeError as exc:
                    print(f"stopped refreshing: {exc}", file=sys.stderr)
                    save_cache(cache_path, cache)
                    return -1
                entry["tags"] = sections if ok else None
                entry["genres"] = [t for tags in sections.values()
                                   for t in tags] if ok else []
            elif "tags" not in entry:
                entry["tags"] = None
            cache[str(wid)] = entry
            done += 1
            if done % 50 == 0:
                save_cache(cache_path, cache)
            time.sleep(FETCH_DELAY)
    finally:
        save_cache(cache_path, cache)
    return done
