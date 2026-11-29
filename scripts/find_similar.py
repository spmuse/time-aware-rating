#!/usr/bin/env python3
"""Find books similar to a seed book, ad-hoc, from FantLab data.

The seed is a FantLab work id or work URL. Candidates come from the seed
work's own "Похожие произведения" (similar works) list — the site's
``/workNNNNNN/analogs`` JSON endpoint — capped at 20, in page order.
Each candidate is then scored against the seed:

    score = similar_base
          + weight_plot          x shared plot devices (Сюжетные ходы)
          + weight_time          x shared time periods (Время действия)
          + weight_setting       x shared setting tags (Место действия)
          + weight_genre         x shared genre/subgenre tags
          + weight_characteristics x shared general characteristics
          + your own rating of the candidate (or of its series):
              +score when he rated it >= 6, -score when <= 3, else 0

Weights live in the [similar] section of config.yaml next to this script
and can be overridden on the command line, so the ranking changes without
touching code. Rank is by score, ties by FantLab average rating, then
title.

Classifier tags are the honest limit of this mode: FantLab serves the
classifier fragment (``/workclassifNNNNNN``) only to a logged-in session,
and only about 10 of 2,335 rated works on a test account are classified at all.
Without a login cookie (``--cookie`` or ``FANTLAB_COOKIE``) the tag part
of the score is skipped and the similar list, the FantLab average rating,
and your own ratings carry the ranking — the report says so plainly
instead of pretending the works have no tags. With a cookie, tags are
fetched for the seed and the candidates and the weighted overlap applies.
``--min-shared`` (shared-tag threshold) only applies when tags are
available for both the seed and the candidate.

Standard library only. No user is hard-coded: the ratings snapshot is
used only to check whether you already rated a candidate. Fetching,
parsing, config and the work-page cache are the shared helpers in
fantlab_common.py next to this script; time_aware_rating.py uses the
same helpers, so a fix to a FantLab page layout lands in one place.

Usage:
    python3 find_similar.py --work <id or URL> [--top N]
        [--snapshot PATH] [--min-shared N] [--out PATH]
        [--config PATH] [--cache PATH] [--ref-date YYYY-MM-DD]
        [--weight-plot X --weight-time X --weight-setting X
         --weight-genre X --weight-characteristics X]
        [--cookie COOKIE]

Exit codes: 0 ok; 1 no similar works, or all filtered out; 2 bad input
or a fetch was blocked.
"""

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fantlab_common import (  # noqa: E402
    CLASSIF_SECTIONS, DEFAULT_CACHE, cookie_value, fail, fetch_analogs,
    fetch_classif, fetch_work_page, latest_snapshot_dir, load_cache,
    load_json, norm_tag, parse_config, parse_date, refresh_cache_entries,
    save_cache)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR.parent / "config.yaml"
DEFAULT_HIDDEN = (
    Path.home() / "workspace" / "goals" / "completed-books-weekly-check"
    / "hidden_files"
)
SIMILAR_ANALOGS_CAP = 20

# Section key -> weight config key, for the tag-overlap part of the score.
SECTION_WEIGHTS = [
    ("plot", "weight_plot"),
    ("time", "weight_time"),
    ("setting", "weight_setting"),
    ("genres", "weight_genre"),
    ("characteristics", "weight_characteristics"),
]
SECTION_LABELS = dict(CLASSIF_SECTIONS)


def parse_work_arg(text):
    """Accept a bare work id or a FantLab work URL; return the int id."""
    match = re.search(r"/work(\d+)", text)
    if match:
        return int(match.group(1))
    if text.strip().isdigit():
        return int(text.strip())
    fail(f"cannot read a FantLab work id from {text!r}; "
         "pass an id like 1989575 or a URL like "
         "https://fantlab.ru/work1989575")


def fmt_avg(avg, votes):
    if avg is None:
        return "no rating"
    return f"{avg:.2f} ({votes} votes)" if votes else f"{avg:.2f}"


def shared_tags(seed_tags, cand_tags):
    """Shared classifier tags per section, as {section: [(seed, cand)]}.

    Comparison uses the normalized tag form (parenthetical qualifiers
    dropped), the full texts are kept for display.
    """
    shared = {}
    for key in seed_tags:
        if key not in cand_tags:
            continue
        cand_norm = {}
        for tag in cand_tags[key]:
            cand_norm.setdefault(norm_tag(tag), tag)
        for tag in seed_tags[key]:
            norm = norm_tag(tag)
            if norm in cand_norm:
                shared.setdefault(key, []).append((tag, cand_norm[norm]))
    return shared


def my_rating(work_id, cycle_id, ratings_by_work, ratings_by_cycle):
    """Your rating of a candidate: (score, scope) or (None, None).

    Scope is "book" when he rated the work itself, "series" when he rated
    another book of the same cycle (best score in that cycle wins).
    """
    if work_id in ratings_by_work:
        return ratings_by_work[work_id], "book"
    if cycle_id and cycle_id in ratings_by_cycle:
        return ratings_by_cycle[cycle_id], "series"
    return None, None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Find books similar to a FantLab work.")
    parser.add_argument("--work", required=True,
                        help="seed work id or FantLab work URL (required)")
    parser.add_argument("--top", type=int, default=10,
                        help="keep only the top N candidates (default: %(default)s)")
    parser.add_argument("--snapshot", default=None,
                        help="ratings.json snapshot (default: latest snapshot)")
    parser.add_argument("--min-shared", type=int, default=1,
                        help="drop candidates sharing fewer tags than this "
                             "(only when tags are available; default: %(default)s)")
    parser.add_argument("--out", default=None,
                        help="markdown report path (default: hidden_files/similar-work<ID>.md)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG),
                        help="weights config (default: %(default)s)")
    parser.add_argument("--cache", default=str(DEFAULT_CACHE),
                        help="shared work-page cache JSON (default: %(default)s)")
    parser.add_argument("--ref-date", default=None,
                        help="reference date YYYY-MM-DD (default: today)")
    parser.add_argument("--weight-plot", type=float, default=None)
    parser.add_argument("--weight-time", type=float, default=None)
    parser.add_argument("--weight-setting", type=float, default=None)
    parser.add_argument("--weight-genre", type=float, default=None)
    parser.add_argument("--weight-characteristics", type=float, default=None)
    parser.add_argument("--cookie", default=None,
                        help="FantLab login cookie for classifier tags "
                             "(or FANTLAB_COOKIE env var)")
    args = parser.parse_args(argv)

    seed_id = parse_work_arg(args.work)
    ref_date = parse_date(args.ref_date, "ref-date") if args.ref_date else date.today()
    if args.top <= 0:
        fail("--top must be positive")
    if args.min_shared < 0:
        fail("--min-shared must be 0 or more")

    cfg = parse_config(args.config)
    for _, key in SECTION_WEIGHTS:
        value = getattr(args, key)
        if value is not None:
            cfg[key] = int(value) if value.is_integer() else value

    cookie = cookie_value(args.cookie)
    cache = load_cache(args.cache)

    # Your own ratings, for the "already rated" flag and bonus.
    ratings_by_work = {}
    ratings_by_cycle = {}
    snapshot_dir = None
    if args.snapshot:
        snapshot_dir = Path(args.snapshot).parent
        ratings = load_json(args.snapshot, "ratings")
    else:
        snapshot_dir = latest_snapshot_dir()
        ratings = (load_json(snapshot_dir / "ratings.json", "ratings")
                   if snapshot_dir else [])
    if ratings:
        for rating in ratings:
            ratings_by_work[rating["work_id"]] = rating.get("score")
        for rating in ratings:
            entry = cache.get(str(rating["work_id"]), {})
            cycle = entry.get("cycle") if isinstance(entry, dict) else None
            if cycle:
                cid = cycle["cycle_work_id"]
                score = rating.get("score")
                if score is not None and (
                        cid not in ratings_by_cycle
                        or score > ratings_by_cycle[cid]):
                    ratings_by_cycle[cid] = score

    # Seed work page (always fresh) and its similar list.
    try:
        status, seed = fetch_work_page(seed_id, cookie)
    except RuntimeError as exc:
        fail(str(exc), code=1)
    if status == 404 or seed is None:
        fail(f"unknown FantLab work {seed_id}", code=1)
    try:
        analogs = fetch_analogs(seed_id, cookie)
    except RuntimeError as exc:
        fail(str(exc), code=1)
    if not analogs:
        fail(f"no similar works listed for {seed['title'] or seed_id} "
             f"(work{seed_id})", code=1)
    analogs = analogs[:SIMILAR_ANALOGS_CAP]

    # Seed classifier tags (login-gated) and cache bookkeeping.
    seed_tags = None
    tags_tried_with_cookie = bool(cookie)
    if cookie:
        try:
            ok, sections = fetch_classif(seed_id, cookie)
        except RuntimeError as exc:
            fail(str(exc), code=1)
        seed_tags = sections if ok else None
    seed_entry = cache.get(str(seed_id), {})
    seed_entry.update({"status": status, "authors": seed.get("authors"),
                       "title": seed.get("title"), "type": seed.get("type"),
                       "cycle": seed.get("cycle"), "avg": seed.get("avg"),
                       "votes": seed.get("votes"),
                       "tags": seed_tags})
    seed_entry["genres"] = [t for tags in (seed_tags or {}).values()
                            for t in tags]
    cache[str(seed_id)] = seed_entry

    # Candidate work pages (cached) and their classifier tags.
    cand_ids = [a["work_id"] for a in analogs if a.get("work_id")]
    try:
        refreshed = refresh_cache_entries(
            cache, cand_ids, cookie, args.cache,
            need_pages=True, need_tags=bool(cookie))
    except RuntimeError as exc:
        fail(str(exc), code=1)
    if refreshed < 0:
        fail("candidate fetch was blocked; cache saved as far as it got",
             code=1)
    save_cache(args.cache, cache)

    rows = []
    dropped_min_shared = 0
    for analog in analogs:
        wid = analog.get("work_id")
        if wid is None:
            continue
        entry = cache.get(str(wid), {})
        cycle = entry.get("cycle") if isinstance(entry, dict) else None
        cycle_id = cycle["cycle_work_id"] if cycle else None
        cand_tags = entry.get("tags") if isinstance(entry, dict) else None
        avg = analog.get("avg")
        if avg is None:
            avg = entry.get("avg")
        votes = analog.get("votes") or entry.get("votes") or 0

        shared = {}
        if seed_tags is not None and cand_tags:
            shared = shared_tags(seed_tags, cand_tags)
        shared_count = sum(len(v) for v in shared.values())
        if seed_tags is not None and cand_tags and shared_count < args.min_shared:
            dropped_min_shared += 1
            continue

        parts = [(f"similar list +{cfg['similar_base']}",
                  cfg["similar_base"])]
        for key, weight_key in SECTION_WEIGHTS:
            n = len(shared.get(key, []))
            if n:
                parts.append((f"{n} shared {SECTION_LABELS.get(key, key)} "
                              f"x{cfg[weight_key]}", n * cfg[weight_key]))
        score = sum(value for _, value in parts)
        score_text = " + ".join(text for text, _ in parts)

        mine, scope = my_rating(wid, cycle_id, ratings_by_work,
                                ratings_by_cycle)
        bonus = 0
        if mine is not None and mine >= 6:
            bonus = mine
        elif mine is not None and mine <= 3:
            bonus = -mine
        if bonus:
            score += bonus
            score_text += f" {'+' if bonus > 0 else '−'}{abs(bonus)} " \
                          f"you rated {mine}"

        rows.append({
            "work_id": wid,
            "authors": analog.get("authors") or entry.get("authors"),
            "title": analog.get("title") or entry.get("title"),
            "type": entry.get("type"),
            "is_cycle": analog.get("is_cycle"),
            "cycle": cycle,
            "avg": avg, "votes": votes,
            "shared": shared, "shared_count": shared_count,
            "tags_known": cand_tags is not None,
            "score": score, "score_text": score_text,
            "my_score": mine, "my_scope": scope,
        })

    if not rows:
        fail("no candidates left after filtering", code=1)
    rows.sort(key=lambda r: (-r["score"],
                            -(r["avg"] if r["avg"] is not None else -1),
                            (r["title"] or "").strip("«»").lower()))
    rows = rows[:args.top]

    out_path = args.out or str(DEFAULT_HIDDEN / f"similar-work{seed_id}.md")
    report = render(seed, seed_tags, tags_tried_with_cookie, rows, cfg,
                    ref_date, args, dropped_min_shared, seed_id,
                    bool(ratings))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(report, encoding="utf-8")

    print(f"seed: {seed.get('authors')} — «{seed.get('title')}» "
          f"(work{seed_id}), {len(analogs)} similar works, "
          f"kept {len(rows)}")
    if seed_tags is None:
        print("tags: unavailable (no login cookie / work unclassified) — "
              "ranking by similar list, FantLab average and your ratings")
    else:
        print(f"tags: seed has {sum(len(v) for v in seed_tags.values())} "
              "classifier tags; weighted overlap applied")
    print("top 5:")
    for i, row in enumerate(rows[:5], 1):
        print(f"  {i}. {row['authors']} — «{row['title']}» "
              f"(score {row['score']}, FantLab {fmt_avg(row['avg'], row['votes'])}"
              f"{', you rated ' + str(row['my_score']) if row['my_score'] is not None else ''})")
    print(f"report: {out_path}")
    return 0


def render(seed, seed_tags, tags_tried_with_cookie, rows, cfg, ref_date,
           args, dropped_min_shared, seed_id, have_ratings):
    lines = []
    title = seed.get("title") or f"work{seed_id}"
    lines.append(f"# Similar to {seed.get('authors')} — «{title}»")
    lines.append("")
    lines.append(f"Built {date.today().isoformat()} (reference date: "
                 f"{ref_date.isoformat()}). Seed: "
                 f"https://fantlab.ru/work{seed_id} "
                 f"({seed.get('type') or '?'})"
                 + (f", FantLab average {fmt_avg(seed.get('avg'), seed.get('votes'))}"
                    if seed.get("avg") is not None else "") + ".")
    lines.append(f"Source: the seed's own \"Похожие произведения\" list "
                 f"({SIMILAR_ANALOGS_CAP} max, page order).")
    lines.append("")
    lines.append("## Seed classifier")
    lines.append("")
    if seed_tags:
        for label, key in CLASSIF_SECTIONS:
            tags = seed_tags.get(key)
            if tags:
                lines.append(f"- **{label}:** {', '.join(tags)}")
    elif tags_tried_with_cookie:
        lines.append("- No classifier tags: the work is unclassified on "
                     "FantLab (or the login cookie was not accepted), so tag "
                     "overlap could not be scored.")
    else:
        lines.append("- Classifier tags unavailable: FantLab serves the "
                     "classifier fragment only to a logged-in session. "
                     "Re-run with `--cookie` (or `FANTLAB_COOKIE`) to score "
                     "tag overlap; without it the ranking below uses the "
                     "similar list, the FantLab average rating, and your "
                     "own ratings only.")
    lines.append("")
    lines.append("## Formula")
    lines.append("")
    lines.append("Score = similar-list base "
                 f"(+{cfg['similar_base']}) + shared plot devices "
                 f"(x{cfg['weight_plot']} each) + shared time period "
                 f"(x{cfg['weight_time']}) + shared setting "
                 f"(x{cfg['weight_setting']} each) + shared genre "
                 f"(x{cfg['weight_genre']} each) + shared characteristics "
                 f"(x{cfg['weight_characteristics']} each) + your rating "
                 "(+score when you rated it 6 or above, −score when 3 or "
                 "below). Ties break by FantLab average rating, then title.")
    lines.append("")
    if dropped_min_shared:
        lines.append(f"Note: {dropped_min_shared} candidate(s) dropped by "
                     f"--min-shared {args.min_shared} (too few shared tags).")
        lines.append("")
    lines.append("## Ranked candidates")
    lines.append("")
    for i, row in enumerate(rows, 1):
        kind = "цикл" if row["is_cycle"] else (row["type"] or "?")
        cycle = ""
        if row["cycle"]:
            cycle = f", cycle «{row['cycle']['cycle_name']}»"
        lines.append(f"### {i}. {row['authors']} — «{row['title']}» "
                     f"(score {row['score']})")
        lines.append("")
        lines.append(f"- Work: https://fantlab.ru/work{row['work_id']} "
                     f"({kind}{cycle})")
        lines.append(f"- Why: {row['score_text']}")
        if row["shared"]:
            for key, _ in SECTION_WEIGHTS:
                pairs = row["shared"].get(key)
                if pairs:
                    lines.append(f"- Shared {SECTION_LABELS.get(key, key)}: "
                                 + ", ".join(a for a, _ in pairs))
        elif not row["tags_known"]:
            lines.append("- Shared tags: unknown (candidate unclassified or "
                         "no login cookie — tags not fetched)")
        lines.append(f"- FantLab average: {fmt_avg(row['avg'], row['votes'])}")
        if row["my_score"] is not None and have_ratings:
            scope = "this book" if row["my_scope"] == "book" else "its series"
            lines.append(f"- Already rated by you: {row['my_score']} "
                         f"({scope})")
        lines.append("")
    lines.append("## Limits")
    lines.append("")
    lines.append("- Candidates come only from the seed's own similar list; "
                 "a seed with a short list (or none) gives a short result, "
                 "however good the tag overlap might be elsewhere.")
    lines.append("- Tag overlap needs a logged-in FantLab session and a "
                 "classified seed and candidate. Only about 10 of 2,335 "
                 "rated works on a test account are classified, so most "
                 "candidates have no tags to compare.")
    lines.append("- Your rating of a candidate's series counts when the "
                 "candidate book itself is unrated; the report says which "
                 "one it is.")
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
