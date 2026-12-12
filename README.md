# Time-Aware Rating

Rank a FantLab user's book series by time-aware rating, and find books
similar to a given book — deterministically, with no reasoning in the loop.

A series you finished last month and rated 7 matters more than a series
you finished five years ago and rated 9, so the ranking multiplies the
last book's rating by a recency coefficient. The coefficients are
configurable in `config.yaml`: change the numbers, re-run the script, and
the ranking updates. The similar-books mode ranks candidates from the seed
work's own "Похожие произведения" (similar works) list on FantLab, plus —
when a login session is available — the overlap of its genre-thematic
classifier tags (plot devices, time period, setting, genres).

## What it does

- Groups a user's rated works into series from the FantLab cycle links,
  takes each series' most recently rated book, and keeps the series when
  that book scored at least `--min-score` (default 6).
- Ranks the kept series by rating × recency coefficient. Default
  coefficients:

  | Last rated | Coefficient |
  |---|---|
  | under 1 month ago | ×10 |
  | 1–6 months ago | ×3 |
  | 6–12 months ago | ×1 |
  | 1–2 years ago | ×0.8 |
  | 2–3 years ago | ×0.6 |
  | 3–5 years ago | ×0.5 |

- Filters the list by rating date, minimum score, author, work type, work
  year, and (where classifier tags exist) genre.
- Finds books similar to a seed work: candidates come from the seed's
  similar list, scored by shared classifier tags (plot devices ×3, time
  period ×2, setting/genre/characteristics ×1) plus your own rating of the
  candidate or its series.

## Requirements

- Python 3.12, standard library only. No third-party packages.
- A ratings snapshot: `ratings.json` as produced by the companion skill
  [fantlab-backup](https://github.com/spmuse/fantlab-backup)
  (run that first; the ranking script reads the latest snapshot by
  default). No user is hard-coded in the scripts: the snapshot's own
  profile supplies the username for the report header.

## Install as an agent skill

```sh
npx skills add spmuse/time-aware-rating
```

Works with Claude Code, Codex, Cursor and other agents supported by skills.sh. The scripts also run standalone with Python 3.12, standard library only.

## Usage

Rank series from the latest snapshot:

```sh
python3 scripts/time_aware_rating.py --out ranking.md
python3 scripts/time_aware_rating.py --ratings snapshots/2026-11-23/ratings.json --ref-date 2026-11-28 --out ranking.md
```

Change the ranking without editing code — edit `config.yaml`, or override
single coefficients on the command line:

```sh
python3 scripts/time_aware_rating.py --coef-1mo 5 --coef-5yr 0.4 --min-score 8 --top 20
```

Plain rating order, with no recency weight:

```sh
python3 scripts/time_aware_rating.py --coef-1mo 1 --coef-6mo 1 --coef-1yr 1 --coef-2yr 1 --coef-3yr 1 --coef-5yr 1
```

Filter by author, type, or work year:

```sh
python3 scripts/time_aware_rating.py --author Ланцов --type роман --year-from 2020 --top 10
```

Find books similar to a seed work (id or full URL):

```sh
python3 scripts/find_similar.py --work 1989575 --top 10
python3 scripts/find_similar.py --work https://fantlab.ru/work1989575 --out similar.md
```

Exit codes: 0 ok, 1 no result (e.g. the seed has no similar works listed,
or all candidates were filtered out), 2 bad input or a blocked fetch.

The ranking script never fetches pages on a plain run: it uses only the
snapshot and the cycle cache (`--cache`, a JSON file of work id → cycle).
Pass `--refresh-cycles` to fetch work pages for ids missing cycle data.
Requests are paced at 0.5 s, with a browser user-agent, and stop when the
site blocks or errors.

## Similar books and the classifier limit

FantLab's genre-thematic classifier (`div#workclassif`: genres, general
characteristics, setting, time period, plot devices such as
"Путешественники (попаданцы)", linearity, reader age) is served only to a
logged-in session, and very few works are classified at all (about 10 of
2,335 rated works on a test account). Without a login cookie the tag part
of the score is skipped and the similar list, the FantLab average rating,
and your own ratings carry the ranking; the report says so. With a cookie,
tags are fetched for the seed and the candidates and the weighted overlap
applies:

```sh
python3 scripts/find_similar.py --work 1989575 --cookie 'PHPSESSID=...; ...'
```

The cookie is sent only to fantlab.ru and is never written to a file; you
can also pass it as the `FANTLAB_COOKIE` environment variable. Tag
comparison drops parenthetical qualifiers, so "Путешественники (попаданцы)
(в прошлое)" matches "Путешественники (попаданцы)".

## How it works

- Series grouping: cycle-linked works group by (cycle id, authors); a
  cycle root with no cycle link joins when its work id is the cycle id and
  the authors match; the rest group by title stem. A stem group with a
  single member is a standalone book, not a series.
- Last-rated book: the max by (date, score); same-day ties go to the
  higher-scored book, then to the book first in group order.
- Similar list: fetched as JSON from `/workNNNNNN/analogs` (20 max, page
  order). A seed with a short list — or none — gives a short result,
  however good the tag overlap might be elsewhere.
- Fetching and parsing live in the shared `scripts/fantlab_common.py`,
  used by both scripts: the cycle link is parsed from the work page info
  line (`цикл <a href='/workNNNNNN'>…</a>`); author, title, type and
  average rating from the work page's `itemprop` fields and `m_NNNNNNN`
  rating spans; the genre tags from the `/workclassifNNNNNN` fragment's
  `/bygenre?wg…` links, grouped by section heading. A plain fetch returns
  404 for FantLab work pages — a browser user-agent is required.

## Files

- `SKILL.md` — the skill instructions (ranking, similar books, weekly
  use, coefficient and filter reference, layout-change recovery), with
  YAML frontmatter carrying the skill metadata
- `config.yaml` — default coefficients, `min_score`, `period_years`, and
  the `[similar]` scoring weights
- `scripts/time_aware_rating.py` — the ranking mode
- `scripts/find_similar.py` — the similar-books mode
- `scripts/fantlab_common.py` — shared fetching, parsing, cache, and
  config helpers

## See also
- [FantLab Backup](https://github.com/spmuse/fantlab-backup) — the companion skill: it backs up a FantLab user's ratings and reviews into the `ratings.json` snapshot this ranking reads. Run the backup first, then rank. The two skills are a pair: backup gives you your data, this one tells you what to read next.

## License

MIT. See `LICENSE`.
