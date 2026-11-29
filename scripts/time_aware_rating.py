#!/usr/bin/env python3
"""Time-aware rating: rank a FantLab user's series by last-book rating x recency.

Reads a ratings snapshot produced by the fantlab-backup skill
(ratings.json), groups the rated works into series using the FantLab cycle
links cached in triton-cycle-cache.json, and ranks each series by

    time-aware rating = last book's rating x recency coefficient

where the coefficient depends on how long ago the last book of the series
was rated. Coefficients live in config.yaml next to this script and can be
overridden on the command line, so the ranking changes without touching code.

Standard library only. No user is hard-coded: the input is a snapshot file,
and the snapshot's own profile.json supplies the username for the report.

Usage:
    python3 time_aware_rating.py [--ratings PATH] [--cache PATH]
        [--config PATH] [--ref-date YYYY-MM-DD]
        [--since YYYY-MM-DD] [--until YYYY-MM-DD]
        [--min-score N] [--coef-1mo X --coef-6mo X --coef-1yr X
                         --coef-2yr X --coef-3yr X --coef-5yr X]
        [--genre TEXT ...] [--exclude-genre TEXT ...]
        [--author TEXT ...] [--type TEXT ...]
        [--year-from YYYY] [--year-to YYYY]
        [--classified-only | --include-unclassified]
        [--top N] [--out PATH] [--latest-volumes PATH]
        [--display-name NAME]
        [--refresh-cycles] [--refresh-genres] [--cookie COOKIE]

Fetching, parsing, config and the work-page cache live in the shared
fantlab_common.py next to this script; find_similar.py uses the same
helpers, so a fix to a FantLab page layout lands in one place.

Exit codes: 0 ok; 1 no series kept, or a fetch was blocked; 2 bad input.
"""

import argparse
import calendar
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fantlab_common import (  # noqa: E402
    DEFAULT_CACHE, DEFAULT_SNAPSHOTS, HOME, cookie_value, fail,
    latest_snapshot_dir, load_cache, load_json, parse_config, parse_date,
    refresh_cache_entries, years_ago)

from pathlib import Path

DEFAULT_OUT = (
    HOME / "workspace" / "goals" / "completed-books-weekly-check"
    / "hidden_files" / "time-aware-rating-candidates.md"
)
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR.parent / "config.yaml"

# Age buckets: (max age in days, config key, label). The last bucket is open.
BUCKETS = [
    (30, "coef_1mo", "<1 month"),
    (182, "coef_6mo", "1-6 months"),
    (365, "coef_1yr", "6-12 months"),
    (730, "coef_2yr", "1-2 years"),
    (1095, "coef_3yr", "2-3 years"),
    (None, "coef_5yr", "3-5 years"),
]

# Labels for the formula table in the report (the age column of the ranked
# table uses the shorter BUCKETS labels instead).
FORMULA_LABELS = ["under 1 month ago", "1–6 months ago", "6–12 months ago",
                  "1–2 years ago", "2–3 years ago", "3–5 years ago"]

# Default coefficients (the user's proposal): the report header names them as
# such only when the run actually uses these values.
DEFAULT_COEFS = {"coef_1mo": 10, "coef_6mo": 3, "coef_1yr": 1,
                 "coef_2yr": 0.8, "coef_3yr": 0.6, "coef_5yr": 0.5}


def title_stem(title):
    """Reduce a book title to its series stem for grouping books that carry
    no cycle link. Strips volume suffixes, subtitles and part numbers."""
    t = title.strip()
    t = re.sub(r"\s+[-–—]\s*\d+.*$", "", t)
    t = re.sub(r"\s*:\s*.*$", "", t)
    t = re.sub(r"\.\s+[^.]*$", "", t)
    t = re.sub(r"\s+(Том|том|Книга|книга|часть|Часть)\s+\S+.*$", "", t)
    t = re.sub(r"\s+\d+\s*$", "", t)
    return t.strip(" «»\"'")


def bucket_for(age_days, cfg):
    for max_days, key, label in BUCKETS:
        if max_days is None or age_days <= max_days:
            return cfg[key], label
    return cfg["coef_5yr"], "3-5 years"  # unreachable


def fmt_num(value):
    """Print a number the way Python would: 100, 7.2, 5.0. A whole-valued
    float keeps its '.0' (10 x 0.5 = 5.0), an int prints bare (9 x 1 = 9)."""
    if isinstance(value, float):
        value = round(value, 6)
    return str(value)


def fmt_coef(value):
    return "×" + fmt_num(value)


def last_rated(members):
    """Most recently rated book in a series. Same-day ties go to the
    higher-scored book; a full tie goes to the member first in group order
    (cycle-linked books come before appended first books)."""
    return max(members, key=lambda item: (item[1]["date_rated"],
                                          item[1]["score"]))[1]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Rank FantLab series by time-aware rating.")
    parser.add_argument("--ratings", help="ratings.json snapshot (default: latest snapshot)")
    parser.add_argument("--cache", default=str(DEFAULT_CACHE),
                        help="cycle cache JSON (default: %(default)s)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG),
                        help="coefficients config (default: %(default)s)")
    parser.add_argument("--ref-date", default=None,
                        help="reference date YYYY-MM-DD (default: today)")
    parser.add_argument("--since", default=None, help="earliest rating date YYYY-MM-DD")
    parser.add_argument("--until", default=None, help="latest rating date YYYY-MM-DD")
    parser.add_argument("--min-score", type=int, default=None)
    parser.add_argument("--coef-1mo", type=float, default=None)
    parser.add_argument("--coef-6mo", type=float, default=None)
    parser.add_argument("--coef-1yr", type=float, default=None)
    parser.add_argument("--coef-2yr", type=float, default=None)
    parser.add_argument("--coef-3yr", type=float, default=None)
    parser.add_argument("--coef-5yr", type=float, default=None)
    parser.add_argument("--genre", action="append", default=[],
                        help="keep series with a work tagged this (repeatable, substring)")
    parser.add_argument("--exclude-genre", action="append", default=[],
                        help="drop series with a work tagged this (repeatable, substring)")
    parser.add_argument("--author", action="append", default=[],
                        help="keep series whose authors contain this (repeatable, substring)")
    parser.add_argument("--type", action="append", default=[],
                        help="keep series whose last book is this type, e.g. роман (repeatable)")
    parser.add_argument("--year-from", type=int, default=None,
                        help="keep series whose last book was published in/after this year")
    parser.add_argument("--year-to", type=int, default=None,
                        help="keep series whose last book was published in/before this year")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--classified-only", action="store_true",
                       help="keep only series whose last book is classified on FantLab")
    group.add_argument("--include-unclassified", action="store_true",
                       help="default: keep classified and unclassified alike")
    parser.add_argument("--top", type=int, default=0,
                        help="keep only the top N series (0 = all)")
    parser.add_argument("--out", default=str(DEFAULT_OUT),
                        help="markdown report path (default: %(default)s)")
    parser.add_argument("--latest-volumes", default=None,
                        help="JSON with hand-checked latest-volume notes per cycle id")
    parser.add_argument("--display-name", default=None,
                        help="name shown in the report header (default: snapshot username)")
    parser.add_argument("--refresh-cycles", action="store_true",
                        help="fetch work pages for ids missing cycle data (polite pace)")
    parser.add_argument("--refresh-genres", action="store_true",
                        help="fetch work pages for ids missing genre data (polite pace)")
    parser.add_argument("--cookie", default=None,
                        help="FantLab login cookie for classifier tags "
                             "(or FANTLAB_COOKIE env var); without it the "
                             "classifier fragment is not served")
    args = parser.parse_args(argv)

    cfg = parse_config(args.config)
    for key in ("coef_1mo", "coef_6mo", "coef_1yr", "coef_2yr", "coef_3yr", "coef_5yr"):
        value = getattr(args, key)
        if value is not None:
            # Keep integer-valued overrides as ints, so scores print bare
            # (9 x 1 = 9) and fractional ones stay floats (10 x 0.5 = 5.0).
            cfg[key] = int(value) if value.is_integer() else value
    if args.min_score is not None:
        cfg["min_score"] = args.min_score

    ref_date = parse_date(args.ref_date, "ref-date") if args.ref_date else date.today()
    since = parse_date(args.since, "since") if args.since else years_ago(ref_date, cfg["period_years"])
    until = parse_date(args.until, "until") if args.until else ref_date
    if since > until:
        fail("--since is after --until")

    ratings_path = args.ratings
    snapshot_dir = None
    if not ratings_path:
        snapshot_dir = latest_snapshot_dir()
        if snapshot_dir is None:
            fail("no snapshot found under " + str(DEFAULT_SNAPSHOTS))
        ratings_path = str(snapshot_dir / "ratings.json")
    else:
        snapshot_dir = Path(ratings_path).parent
    ratings = load_json(ratings_path, "ratings")
    if not isinstance(ratings, list) or not ratings:
        fail(f"no ratings in {ratings_path}", code=1)
    snapshot_date = snapshot_dir.name if snapshot_dir else "?"
    user = user_id = "?"
    profile_path = snapshot_dir / "profile.json" if snapshot_dir else None
    if profile_path and profile_path.is_file():
        profile = load_json(profile_path, "profile")
        user = profile.get("user", "?")
        user_id = profile.get("user_id", "?")

    cache = load_cache(args.cache)

    considered = []
    for index, rating in enumerate(ratings):
        try:
            rated = date.fromisoformat(rating["date_rated"])
        except (KeyError, ValueError):
            continue
        if since <= rated <= until and rating.get("score", 0) >= cfg["min_score"]:
            considered.append((index, rating))
    if not considered:
        fail("no ratings in the selected window/score range", code=1)

    if args.refresh_cycles or args.refresh_genres:
        cookie = cookie_value(args.cookie)
        if args.refresh_genres and not cookie:
            print("warning: genre tags need a FantLab login cookie "
                  "(--cookie or FANTLAB_COOKIE); without one the classifier "
                  "fragment returns 404 and no tags are recorded",
                  file=sys.stderr)
        work_ids = sorted({rating["work_id"] for _, rating in considered})
        refreshed = refresh_cache_entries(cache, work_ids, cookie, args.cache,
                                          need_pages=args.refresh_cycles,
                                          need_tags=args.refresh_genres)
        if refreshed < 0:
            fail("cycle/genre refresh was blocked; cache saved as far as it got", code=1)
        print(f"refreshed {refreshed} work pages into the cache")

    missing = sum(1 for _, rating in considered
                  if str(rating["work_id"]) not in cache)
    if missing:
        print(f"warning: {missing} rated works are not in the cycle cache; "
              "run with --refresh-cycles to resolve them", file=sys.stderr)

    grouped, standalone = group_series_indexed(considered, cache)

    rows = []
    for key, members in grouped:
        last = last_rated(members)
        age = (ref_date - date.fromisoformat(last["date_rated"])).days
        if age < 0:
            age = 0
        coef, age_label = bucket_for(age, cfg)
        score = last["score"] * coef
        kind, cycle_id, cycle_name, authors = key
        rows.append({
            "kind": kind, "cycle_id": cycle_id, "name": cycle_name,
            "authors": authors, "last": last, "age": age,
            "age_label": age_label, "coef": coef, "score": score,
            "members": [m for _, m in members],
            "uncertain": kind == "stem",
        })

    # Series-level filters.
    def genre_tags(row):
        tags = []
        for member in row["members"]:
            entry = cache.get(str(member["work_id"]), {})
            tags.extend(entry.get("genres") or [])
        return tags

    if args.genre or args.exclude_genre:
        known = sum(1 for _, rating in considered
                    if cache.get(str(rating["work_id"]), {}).get("genres"))
        if known == 0:
            print("warning: no genre data in the cache at all "
                  "(only classified works carry genre tags); "
                  "run with --refresh-genres and a login cookie first",
                  file=sys.stderr)
    filtered = []
    for row in rows:
        if args.author and not any(
                sub.lower() in row["authors"].lower() for sub in args.author):
            continue
        if args.type and row["last"].get("type", "").lower() not in [
                t.lower() for t in args.type]:
            continue
        if args.year_from is not None and (row["last"].get("year") or 0) < args.year_from:
            continue
        if args.year_to is not None and (row["last"].get("year") or 0) > args.year_to:
            continue
        if args.classified_only and not row["last"].get("classified"):
            continue
        tags = [t.lower() for t in genre_tags(row)]
        if args.genre and not any(
                sub.lower() in tag for sub in args.genre for tag in tags):
            continue
        if args.exclude_genre and any(
                sub.lower() in tag for sub in args.exclude_genre for tag in tags):
            continue
        filtered.append(row)
    rows = filtered
    if not rows:
        fail("no series left after filtering", code=1)

    rows.sort(key=lambda r: (-r["score"],
                            -date.fromisoformat(r["last"]["date_rated"]).toordinal(),
                            -r["last"]["score"],
                            (r["name"] or "").strip("«»").lower()))
    if args.top and args.top > 0:
        rows = rows[:args.top]

    latest = {}
    latest_checked = ""
    if args.latest_volumes:
        data = load_json(args.latest_volumes, "latest volumes")
        latest_checked = data.get("checked", "")
        latest = data.get("notes", {})

    authors = len({rating["authors"] for _, rating in considered})
    report = render(rows, standalone, cfg, ref_date, since, until,
                    len(considered), len(ratings), authors, ratings_path,
                    snapshot_date, args.display_name or user, user, user_id,
                    latest, latest_checked)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(report, encoding="utf-8")

    print(f"considered {len(considered)} ratings "
          f"({len({r['authors'] for _, r in considered})} authors), "
          f"kept {len(rows)} series, "
          f"{len(standalone)} standalone books excluded")
    print("top 5:")
    for i, row in enumerate(rows[:5], 1):
        print(f"  {i}. {row['authors']} — {row['name']} "
              f"({fmt_num(row['score'])}, last: {row['last']['title']}, "
              f"{row['last']['date_rated']}, {row['last']['score']})")
    print(f"report: {args.out}")
    return 0


def group_series_indexed(considered, cache):
    """Group rated works into series, in three passes.

    Pass 1: works whose page carries a cycle link join the group keyed by
    (cycle_work_id, authors), in ratings-file order.
    Pass 2: a rated work with no cycle link that IS a cycle root (its work
    id is a cycle id) joins that cycle's group when its authors match the
    group's authors. Roots are appended after the cycle-linked books, so
    on a same-day, same-score tie the cycle-linked book is last-rated.
    A root whose authors match no group (e.g. a multi-author cycle rated
    under 'Межавторский цикл') falls to title-stem grouping.
    Pass 3: the rest are grouped by title stem; stem groups with a single
    member are standalone books, not series.

    Returns (series, standalone); each series is (key, members) with key
    ("cycle", cycle_work_id, display_name, authors) or
    ("stem", stem, stem, authors) — the stem itself is the display name.
    """
    def cycle_of(rating):
        entry = cache.get(str(rating["work_id"]), {})
        return entry.get("cycle") if isinstance(entry, dict) else None

    groups = {}
    order = []
    cycle_groups = {}
    placed = set()
    for index, rating in considered:
        cycle = cycle_of(rating)
        if not cycle:
            continue
        key = ("cycle", cycle["cycle_work_id"], cycle["cycle_name"], rating["authors"])
        if key not in groups:
            groups[key] = []
            order.append(key)
            cycle_groups.setdefault(cycle["cycle_work_id"], []).append(key)
        groups[key].append((index, rating))
        placed.add(index)
    for index, rating in considered:
        if index in placed or cycle_of(rating):
            continue
        keys = cycle_groups.get(rating["work_id"])
        if not keys:
            continue
        for key in keys:
            if key[3] != rating["authors"]:
                continue
            groups[key].append((index, rating))
            placed.add(index)
            break
    for index, rating in considered:
        if index in placed:
            continue
        stem = title_stem(rating["title"]).lower()
        key = ("stem", stem, stem, rating["authors"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((index, rating))
        placed.add(index)
    series = []
    standalone = []
    for key in order:
        members = groups[key]
        if key[0] == "stem" and len(members) < 2:
            standalone.extend(members)
            continue
        series.append((key, members))
    return series, standalone


def render(rows, standalone, cfg, ref_date, since, until, considered_count,
           total_count, authors_count, ratings_path, snapshot_date,
           display_name, user, user_id, latest, latest_checked):
    lines = []
    lines.append("# Time-aware rating — series-continuation candidates")
    lines.append("")
    lines.append(f"Built {date.today().isoformat()} for {display_name} "
                 f"(FantLab {user} / user{user_id}). Reference date: {ref_date.isoformat()}.")
    lines.append(f"Source: FantLab backup snapshot {snapshot_date} "
                 f"(ratings.json, {total_count:,} ratings).")
    lines.append("")
    is_default = all(cfg[key] == value for key, value in DEFAULT_COEFS.items())
    if is_default:
        lines.append("## Formula (default proposal — correct it if the buckets are wrong)")
    else:
        lines.append("## Formula")
    lines.append("")
    lines.append("**Time-aware rating = last book's rating × recency coefficient**, "
                 "where the coefficient")
    lines.append("depends on how long ago the last book of the series was rated:")
    lines.append("")
    lines.append("| Last rated | Coefficient |")
    lines.append("|---|---|")
    for (_, key, _), label in zip(BUCKETS, FORMULA_LABELS):
        lines.append(f"| {label} | {fmt_coef(cfg[key])} |")
    lines.append("")
    if is_default:
        lines.append("So a 9 from five years ago scores 4.5 — about the same as a 7 from three years")
        lines.append("ago (4.2) — while a 7 from last month scores 70 and tops the list. The ranking")
        lines.append("below is sorted by this final score,")
    else:
        lines.append("The ranking below is sorted by this final score,")
    lines.append("ties broken by more recent last rating, then higher score, "
                 "then series name.")
    lines.append("")
    lines.append("## Counts")
    lines.append("")
    lines.append(f"- Ratings considered: {considered_count} "
                 f"(rated {since.isoformat()} to {until.isoformat()}, "
                 f"score ≥ {fmt_num(cfg['min_score'])}, {authors_count} authors).")
    lines.append(f"- Series kept: {len(rows)} "
                 f"(last rated book in the series scored ≥ {fmt_num(cfg['min_score'])}).")
    lines.append("- Series grouped from FantLab cycle links on each work's page; "
                 "first books of a series (which carry no cycle link themselves) "
                 "join their series by work id when their authors match.")
    uncertain = sum(1 for row in rows if row["uncertain"])
    lines.append(f"- Uncertain series: {uncertain} "
                 "(grouped by title stem only, no cycle link found on any member).")
    lines.append(f"- Standalone books excluded (no cycle, no series): "
                 f"{len(standalone)} — listed at the bottom.")
    lines.append("")

    if latest:
        lines.append(f"## Top 10 — latest volume check (checked {latest_checked})")
        lines.append("")
        lines.append("For each of the top 10 series, the latest volume visible on "
                     "Author.Today / FantLab")
        lines.append("and whether a volume newer than the last rated one already exists.")
        lines.append("")
        for i, row in enumerate(rows[:10], 1):
            note = latest.get(str(row["cycle_id"])) if row["cycle_id"] else None
            lines.append(f"### {i}. {row['authors']} — {row['name']} "
                         f"(time-aware rating {fmt_num(row['score'])})")
            lines.append(f"- Last rated: «{row['last']['title']}», "
                         f"{row['last']['date_rated']}, score {row['last']['score']}.")
            lines.append(f"- {note}" if note else "- Latest volume: not checked.")
            lines.append("")
    else:
        lines.append("## Top 10")
        lines.append("")
        lines.append("Latest-volume checks are a separate step: this run only "
                     "ranks the series. Pass --latest-volumes with hand-checked "
                     "notes to include them here.")
        lines.append("")
        for i, row in enumerate(rows[:10], 1):
            lines.append(f"{i}. {row['authors']} — {row['name']} "
                         f"({fmt_num(row['score'])}; last: «{row['last']['title']}», "
                         f"{row['last']['date_rated']}, score {row['last']['score']})")
        lines.append("")

    lines.append("## Full ranked list")
    lines.append("")
    lines.append("| # | Series | Author | Last rated book | Rated | Score | Age | Coef | Time-aware rating | Note |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for i, row in enumerate(rows, 1):
        if row["kind"] == "cycle":
            series_cell = f"[{row['name']}](https://fantlab.ru/work{row['cycle_id']})"
        else:
            series_cell = row["name"]
        note = "uncertain grouping" if row["uncertain"] else ""
        lines.append(f"| {i} | {series_cell} | {row['authors']} | "
                     f"{row['last']['title']} | {row['last']['date_rated']} | "
                     f"{row['last']['score']} | {row['age_label']} | "
                     f"{fmt_coef(row['coef'])} | **{fmt_num(row['score'])}** | {note} |")
    lines.append("")

    lines.append("## Could not resolve / excluded")
    lines.append("")
    lines.append("### Uncertain series (grouped by title stem only)")
    lines.append("")
    for row in rows:
        if row["uncertain"]:
            dates = sorted(m["date_rated"] for m in row["members"])
            if dates[0][:7] == dates[-1][:7]:
                year, month = dates[0].split("-")[:2]
                when = (f"{len(row['members'])} books rated "
                        f"{calendar.month_abbr[int(month)]} {year}")
            else:
                when = (f"{len(row['members'])} books rated "
                        f"{dates[0]} to {dates[-1]}")
            name = row["name"]
            display = "«" + name[:1].upper() + name[1:] + "»" if name else name
            lines.append(f"- {row['authors']} — {display} "
                         f"({when}, last "
                         f"{row['last']['date_rated']}, score {row['last']['score']}, "
                         f"time-aware rating {fmt_num(row['score'])}). "
                         f"No FantLab cycle link on any member; grouped by shared title stem.")
    if not any(row["uncertain"] for row in rows):
        lines.append("- None.")
    lines.append("")
    lines.append("### Standalone books (no series found — excluded, not candidates)")
    lines.append("")
    for _, rating in sorted(standalone, key=lambda item: item[1]["date_rated"], reverse=True):
        year = f" ({rating['year']})" if rating.get("year") else " (None)"
        lines.append(f"- {rating['authors']} — «{rating['title']}»{year}, "
                     f"rated {rating['date_rated']}, score {rating['score']}")
    if not standalone:
        lines.append("- None.")
    lines.append("")
    lines.append("## Notes")
    lines.append("")
    lines.append("- Cycle names are FantLab's own (e.g. Afanasyev's series is listed as "
                 "«Пекин», Tekshin's shared universe as «Паутина Миров», Sugralinov's as "
                 "«Двадцать два несчастья»).")
    lines.append("- Author names are shown as in the ratings file; grouping keys on the "
                 "authors string as written.")
    lines.append("- First books of a series (no cycle link on their own page) join "
                 "their series when their work id is the cycle id and their authors "
                 "match the books' authors; a first book that matches no series is "
                 "listed as standalone.")
    lines.append("- Genre filters (--genre / --exclude-genre) only match works that carry "
                 "FantLab's genre classifier block, and only about 10 of 2,335 rated works "
                 "are classified at all — so a genre filter usually matches very little. "
                 "Use --refresh-genres with a FantLab login cookie (--cookie or "
                 "FANTLAB_COOKIE) to fetch the tags that do exist; without a login "
                 "the classifier fragment is not served.")
    lines.append("- Time period is filtered on the rating date (--since / --until) and on "
                 "the work's publication year (--year-from / --year-to). The classifier's "
                 "own time-period field (Время действия) exists only on classified works.")
    lines.append("- Cycle data cached in triton-cycle-cache.json in the goal folder, "
                 "so a re-run does not refetch.")
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
