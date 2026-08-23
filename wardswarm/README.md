# wardswarm

A master bot driving a swarm of small side bots to build an index of
**singles-ward meeting times** (YSA, mid-singles, single adult), with sources
and confidence attached to every row.

Standard library only. No install step. `python3 -m wardswarm demo` runs the
whole pipeline offline against bundled fixtures.

---

## The shape of it

```
                    ┌──────────────┐
   seed region ────▶│  MASTER BOT  │  frontier · routing · budgets · retries
                    └──────┬───────┘  concurrency · phases · bookkeeping
                           │  one task fans out to every bot that accepts its kind
   ┌───────────┬───────────┼───────────┬────────────┬───────────┐
   ▼           ▼           ▼           ▼            ▼           ▼
 grid       locator      search      fetch       extract     classify    (discovery)
 region→    tile→        query→      page→       parse→      parse→
 tiles      records      pages       cached      times       kind/age
   │           │                                  │            │
   └───────────┴──────────── evidence ────────────┴────────────┘
                           (append-only, in SQLite)
                                   │
              resolve  ──▶  validate + watch  ──▶  export      (finalize phases)
              vote &          flag & score          json/csv/
              dedupe                                ics/md
```

The master owns everything that must be owned centrally. The side bots are
tiny and stateless: each declares which task kinds it accepts and implements
one coroutine that returns *facts it learned* and *work it discovered*. Adding
the 30th bot is a 20-line file plus a `@register` decorator; the master needs
no changes.

```
$ python3 -m wardswarm bots
classify       accepts[parse]     decides what kind of unit a page describes
export         accepts[export]    writes json / csv / ics / markdown
extract        accepts[parse]     pulls meeting times out of a fetched page
fetch     net  accepts[page]      the only side bot that pulls a page
geo       net  accepts[geocode]   fills in coordinates
grid           accepts[region]    turns a region into tiles, splits hot ones
locator   net  accepts[tile]      queries the directory for one tile
resolve        accepts[resolve]   turns claims into one row per ward
search    net  accepts[query]     finds candidate pages
stake          accepts[stake]     expands a stake name into targeted queries
validate       accepts[validate]  the swarm's own critic
watch          accepts[validate]  diffs this run against the last one
```

## Why the swarm is wide but not rude

Width is spread *across* hosts, never aimed at one. Every outbound request from
every bot passes through a single per-host gate (`politeness.py`):

* `robots.txt` fetched once per host and obeyed, `Crawl-delay` included;
* a token bucket caps requests/second **per host**, so 200 workers against one
  host behave exactly like one polite client;
* a semaphore caps in-flight requests per host;
* `429`/`503` with `Retry-After` parks that host for the whole swarm;
* repeated failures trip a circuit breaker;
* conditional GETs (ETag / Last-Modified) plus a SQLite cache, so a re-run
  costs a fraction of the first run;
* the master's `Elastic` limiter halves global concurrency when the error rate
  crosses 25% and opens up again only while things are healthy.

The parallelism pays off because the frontier spans many hosts, not because any
one host is hit hard. There is nothing here for evading rate limits, bypassing
authentication, or defeating bot detection, and please don't add any — check a
site's terms before pointing this at it.

## Five ideas that make the output trustworthy

**1. Evidence is append-only.** No bot overwrites a fact. Every claim is a row:
value, source URL, which bot, confidence, and the sentence it came from. The
resolver decides truth at the end. That is what makes a hundred concurrent
writers safe.

**2. Times are scored by cue proximity, not presence.** A stake page has
"sacrament meeting" near every time and "fireside" near one of them; only
distance tells them apart. Negative cues (institute, FHE, break-the-fast, ward
council, office hours) veto even when a positive cue sits slightly nearer,
because a wrong time is worse than a missing one. `9:00 AM to 5:00 PM` is
recognised as a door being open, not a meeting starting.

```
$ python3 -m wardswarm extract fixtures/pages/provo-ysa-12.html
09:00  score=0.945  cue='sacrament meeting'
    ... Sunday Schedule Sacrament Meeting | 9:00 AM | Second hour | 10:10 AM | Weekday Institute meet
```
(the 10:10 second hour, the 7:00 PM institute and the 8:00 PM activity on that
page are all correctly rejected)

**3. Evidence goes to the unit the *page* names, not the unit you searched
for.** A stake page listing twelve wards yields twelve attributions, one per
ward. Search engines return pages about the wrong ward constantly; attaching
those times to whatever query surfaced them is how a scraper quietly poisons
its own index.

**4. Identical claims can only be counted once.** A unique index on
`(key, field, value, source_url, bot)` means a page reached by thirty different
queries still gets one vote, so the confidence-weighted vote reflects
independent sources rather than crawl topology.

**5. Nothing is certain and the output says so.** Confidence is capped at 0.95,
disagreements are kept as recorded conflicts rather than discarded, and rows
carry flags: `no_time`, `conflicting_times`, `single_source`, `unusual_start`,
`kind_uncertain`, `implausible_time`, `no_coordinates`.

## Adaptive tiling

Directory endpoints cap results, so one query over a whole state silently loses
most of it. The grid bot covers the region in tiles; when a tile comes back at
the cap, the locator bot hands four smaller tiles back to the master. Sparse
desert stays one tile, dense corridors subdivide four or five levels deep on
their own.

## Usage

```bash
python3 -m wardswarm demo                      # offline, bundled fixtures
python3 -m wardswarm bots                      # what's registered
python3 -m wardswarm extract page.html         # tune the extractor on one page
python3 -m wardswarm report --db state.db      # print the resolved index

python3 -m wardswarm run \
    --region-file regions/utah-county.json \
    --config config.json --workers 24 --out out/

python3 -m wardswarm run --bbox 33.3,-112.0,33.7,-111.6 --name "East Valley AZ"
python3 -m wardswarm run --query "Mesa Arizona YSA stake meeting times"
python3 -m wardswarm run --resume            # pick up an interrupted run
python3 -m wardswarm run --offline            # cache and fixtures only
```

Outputs land in `out/`: `wards.json`, `wards.csv`, `wards.ics` (subscribable
calendar), `summary.md`, and `changes.json` (diff against the previous run).

## Pointing the locator bot at a real source

Endpoints are **configuration, not code**. The official meetinghouse locator is
a private JSON API behind a web app: its path and response shape are not
published and do change, so `config.json` takes a URL template, the dotted path
to the record list, and a field map:

```json
{
  "locator": {
    "provider": "http",
    "endpoint": "https://example.org/api/search?bbox={minlat},{minlng},{maxlat},{maxlng}&limit={limit}",
    "records_path": "results.units",
    "fieldmap": {
      "name": "name", "unit_number": "unitNumber", "address": "physicalAddress",
      "lat": "coordinates.lat", "lng": "coordinates.lng",
      "stake": "parent.name", "sacrament_time": "meetingTime", "url": "detailUrl"
    }
  },
  "search": {"provider": "http", "endpoint": "...{q}...", "results_path": "items",
             "url_field": "link"},
  "politeness": {"rate_per_sec": 0.5, "per_host": {"slow.example.org": {"rate_per_sec": 0.1}}}
}
```

Available placeholders: `{minlat} {minlng} {maxlat} {maxlng} {lat} {lng}
{radius} {limit}`. Set `fetch.user_agent` to something with a real contact
address before running against anything live.

## Known limits

* A page that never spells out a unit name in `... Ward` / `... Branch` form
  gets its times dropped rather than misattributed. That is the deliberate
  trade: precision over recall.
* Times are recorded as wall-clock local time with no timezone attached; the
  ICS export assumes `America/Denver`. Change it in `bots/export.py` or add a
  timezone field if you index more than one zone.
* Meeting times rotate (often each January, and whenever a stake redraws
  boundaries), and stake conference weekends replace regular meetings. Treat
  any index as stale until re-run — that is what `watch` and `changes.json`
  are for.
* The bundled fixtures are **synthetic**. The wards, addresses and unit numbers
  in `fixtures/` are invented for testing and must never be published as real.

## Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

73 tests: cue scoring and every false-positive class, unit-name detection,
classification, tiling and subdivision, the weighted vote, entity merging,
store dedupe, the token bucket and circuit breaker, the elastic limiter, master
fan-out/dedupe/budgets/retry/isolation, and one end-to-end run of the whole
swarm that asserts the exact index the fixtures should produce.
