# Testing strategy

invenio-search-paradedb replaces OpenSearch, so it must answer like OpenSearch
(correctness) and answer from ParadeDB's index (performance). The second is
easy to miss: a search part pg_search can't express falls back to SQL and
still returns the right results, only slower, and on a small hosted database
a slow aggregation over many documents can take the server down. Both bugs
found in production in December 2026 were of this kind (a `terms` facet with
`include` on segments without the field, dates before 1900), and both stayed
hidden locally because the test data had every field in every document.

The tests are therefore organised in layers. Layer 1 runs in CI on every
push; layers 2–4 are run by hand before releases or when investigating.

| Layer | What it answers | Where | Status |
|---|---|---|---|
| Unit and live tests | Does each feature work like OpenSearch? | `tests/test_*.py` | done |
| 1. Execution paths | Does each supported search part stay in ParadeDB? How many round trips? | `tests/test_paths.py`, `tests/test_pushdown.py` | done |
| 1. Properties (Hypothesis) | Do ParadeDB and SQL agree on any data? | `tests/test_properties.py` | started |
| InvenioRDM suites | Do the v14 modules pass on ParadeDB? | `integration/` | done |
| 2. Replay | How fast are real InvenioRDM searches on real data, compared with OpenSearch? | `benchmark/` | planned |
| 3. Timing trends | Did a change make something slower? | – | planned |
| 4. Load | How do concurrent searches behave, how much memory do they take? | – | planned |

```bash
docker compose up -d
export PARADEDB_TEST_URI=postgresql+psycopg2://invenio:invenio@localhost:5432/invenio
uv run pytest                                  # everything, as in CI
HYPOTHESIS_PROFILE=thorough uv run pytest tests/test_properties.py
```

## Layer 1: execution paths

`tests/test_paths.py` runs every supported query and aggregation on a corpus
of awkward documents with `SEARCH_PARADEDB_FALLBACK = "error"`, which rejects
a search as soon as any part needs SQL (see "SQL fallbacks" in the README):

- each document is written to its own index segment
  (`paradedb.global_mutable_segment_rows = 0`), with missing fields, empty
  arrays, and dates in the years 900, 1880 and 2150;
- `PUSHED_DOWN` queries and `AGGS_IN_PARADEDB` must not raise; the
  aggregations must equal the SQL engine's results;
- `SQL_FALLBACK` queries and `AGGS_IN_SQL` must fall back (if one doesn't,
  ParadeDB learnt it: move it to the ParadeDB list) and give the SQL
  engine's results;
- statement budgets: a search sends 3 statements (catalog, hits, count),
  4 with aggregations; each is a round trip (about 7 ms to a hosted
  database);
- sorted searches use the Top K scan.

`tests/test_pushdown.py` reads the query plans (`EXPLAIN`): no row filters
for the queries ParadeDB runs, Top K and the Aggregate Scan for an RDM-like
search.

When adding a query or aggregation feature, add it to one of the lists; when
fixing a fallback, move it.

### Properties (Hypothesis)

[Hypothesis](https://hypothesis.readthedocs.io/) generates the cases nobody
thought of. `tests/test_properties.py` has:

- dates: any instant from the year 1 to 9999 survives normalisation (four-
  digit years, also on Linux); `2020` and `2020-05` start their period;
- agreement: for generated documents (any of the fields, or none; dates in
  any year; written in 1–4 segments), queries and aggregations (`terms` with
  `size`, `include`, `exclude` and sub-aggregations, metrics, ranges,
  histograms, the yearly range date histogram), ParadeDB's aggregations equal
  the SQL engine's;
- path: with dates from 1000 to 2999, the same aggregations stay in ParadeDB.

Profiles (`HYPOTHESIS_PROFILE`, registered in `tests/conftest.py`): `dev`
(default, 20 examples per property), `ci` (50, derandomized: the same
examples on every run) and `thorough` (1,000; about 4 minutes). Run
`thorough` after changing query or aggregation code. A failing example is
printed in its smallest form and kept in `.hypothesis/`; pin it with
`@example` on the property and add a regression test.

Found so far: `sum_other_doc_count` counting documents without the field,
range date histograms without values going to SQL, and a crash for dates in
the year 9999.

Next properties:

- queries: results equal OpenSearch's (in the integration environment,
  which runs OpenSearch), and invariants that need no reference: adding a
  filter never adds hits, `search_after` pages concatenate to one sorted
  search, a scroll returns every document once;
- `query_string`: printing and parsing a generated query gives the same
  query;
- a state machine (`RuleBasedStateMachine`) of index, update, delete,
  refresh and mapping changes against a dictionary model, for the stateful
  parts: sort columns, column sync after mapping changes, `seq_no`, aliases;
- documents generated from InvenioRDM's record JSON schema
  ([hypothesis-jsonschema](https://github.com/python-jsonschema/hypothesis-jsonschema)).

## Layer 2: replaying real searches (planned)

`benchmark/bench.py` times seven searches on synthetic records against
OpenSearch; `benchmark/diagnose.py` times one search on a running instance.
The replay harness will combine them:

- data: an export of an instance's search table (public records only: the
  documents hold access information), loaded into ParadeDB and OpenSearch,
  and a generator that scales it to 1M records keeping field coverage,
  cardinalities and date spread;
- searches: the requests InvenioRDM sends (captured as in `diagnose.py`),
  varied over the instance's sort options, facet filters, communities and
  typical `q` strings;
- per search: whether the results agree, median and 95th percentile on both
  backends, statement count and the path taken; a table like the one in
  `benchmark/README.md`, plus the differences.

## Layer 3: timing trends (planned)

- [pytest-benchmark](https://pypi.org/project/pytest-benchmark/) for
  per-feature timings on both backends, saved as JSON and compared between
  runs (`--benchmark-compare-fail=median:20%`). On a fixed machine: timings
  on shared CI runners are too noisy.
- [pytest-codspeed](https://codspeed.io/docs/reference/pytest-codspeed) for
  the Python-only parts (query string parser, query compiler, conversion of
  results): its CPU simulation gives stable numbers on ordinary CI runners.

## Layer 4: load and memory (planned)

[Locust](https://locust.io/) with a user class that calls the client
directly, to load ParadeDB and OpenSearch alike, or InvenioRDM's REST API on
a staging instance. During a run, watch the database server's memory,
temporary files and WAL growth: whether one heavy search can take down a
small server, as on 2026-12-05.

Not suitable: OpenSearch Benchmark measures through the OpenSearch client
over HTTP and has no way to plug in another client; pg_search's benchmarks
and `paradedb/benchmarker` measure SQL, not this package.

## In production

- `SEARCH_PARADEDB_FALLBACK = "warn"` logs unexpected fallbacks (ParadeDB
  refused an aggregation, or its result was incomplete) at WARNING, once per
  process and cause; invenio-rdm-starter sends them to Sentry (GlitchTip) as
  issues.
- `benchmark/diagnose.py` shows the statements, plans, settings and index
  segments of one search on a running instance.
- Useful on the database: `pg_stat_statements`, `auto_explain` with
  `log_min_duration`.
