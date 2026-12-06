# Changes

## 0.4.5 (2026-12-06)

- Settings that re-project documents (`index.paradedb.field_names`,
  `index.paradedb.sort_fields` without new columns) write them in batches of
  500, each in its own transaction, before the settings take effect; then
  documents written meanwhile are re-projected again, once transactions that
  may have used the old settings have ended. 0.4.4 wrote them in one
  transaction, which ran a ParadeDB Cloud server out of memory with 55,000
  documents (`invenio paradedb field-names`).

## 0.4.4 (2026-12-06)

- `exists` (and `field:*`) on text fields runs in ParadeDB: documents list
  the text fields they have under `_field_names`, like OpenSearch, when
  `index.paradedb.field_names` is set (default for new indices: all text
  fields; a list selects fields). `invenio paradedb field-names` sets it on
  existing indices and re-projects only the documents containing the fields.
- A search the database cancels (`statement_timeout`) fails with
  `query_shard_exception` (400), as a query OpenSearch rejects, instead of a
  database error (InvenioRDM: invalid query instead of an internal error),
  and is logged as a warning (`search cancelled`).

## 0.4.3 (2026-12-06)

- A process forked from one that used the database (Celery's prefork
  workers, after the pg_search check at startup) gets its own connections
  instead of sharing the parent's pooled ones, which failed over TLS with
  "SSL error: bad record mac".

## 0.4.2 (2026-12-06)

- `invenio paradedb` commands: `status` (pg_search versions, indices,
  documents, size, segments), `update-extension`, `sort-fields` (sort columns
  for existing indices), and `missing SERVICE [--queue]` (records missing from
  the search index, queued for indexing without re-indexing all of them).

## 0.4.1 (2026-12-06)

- `terms` aggregations: documents without the field are no longer counted
  in `sum_other_doc_count` when ParadeDB's null bucket is cut off by `size`.
- Range `date_histogram`s stay in ParadeDB when no matched document has the
  field, no longer fail for dates in the year 9999, and remember their
  widened span: later searches save two round trips.
- Tests: execution path matrix (`tests/test_paths.py`) and Hypothesis
  property tests (`tests/test_properties.py`); see TESTING.md.

## 0.4.0 (2026-12-06)

- Searches report and bound the parts that run in SQL instead of inside
  ParadeDB (see "SQL fallbacks" in the README):
  - `SEARCH_PARADEDB_FALLBACK` (`"warn"`): aggregations ParadeDB refuses, or
    whose result is incomplete, are logged at WARNING (once per process and
    cause), not DEBUG; `"error"` rejects searches that need SQL (for tests),
    `"allow"` logs at DEBUG only.
  - `SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES` (`True`): `False` rejects
    queries that run in SQL, like OpenSearch's `search.allow_expensive_queries`.
  - `SEARCH_PARADEDB_FALLBACK_MAX_ROWS` (100,000) and
    `SEARCH_PARADEDB_FALLBACK_TIMEOUT` (`"10s"`): aggregations computed in SQL
    over more matching documents, or running longer, are returned empty with a
    warning instead of loading the database server.

## 0.3.3 (2026-12-06)

- Dates before the year 1000 are written with four-digit years on Linux too
  (`0900-01-01`, not `900-01-01`): glibc's `strftime` doesn't pad them, so
  indexing such a date range failed on Python 3.11 and `key_as_string`
  values were wrong.

## 0.3.2 (2026-12-06)

- `terms` aggregations with `include` or `exclude` work around a pg_search
  0.27.1 error ("str_dict_column must exist for string column", when an index
  segment has no values for the field): ParadeDB returns all keys and they are
  filtered here. Before, the error sent all aggregations of the search to the
  SQL engine; InvenioRDM Starter's subjects and file type facets made a
  community search take seconds.
- If ParadeDB still refuses the aggregations, only those filtering keys go to
  SQL; the others stay pushed down.
- A `date_histogram` on a `date_range` field stays in ParadeDB when dates
  fall outside 1900–2100 (e.g. records from the 1880s): the span widens to
  the earliest and latest dates, up to 5,000 buckets. ParadeDB's range
  buckets are matched by their bounds, as some versions add buckets (`*-*`).
  Before, two old records sent the publication date facet of every
  all-records search to SQL (3 s over 115,000 records).
- The SQL engine writes the kept keys of a `terms` aggregation in one
  statement instead of one round trip per key.

## 0.3.1 (2026-12-05)

- Unsorted scans (`sort: ["_doc"]`, scroll, `helpers.scan`) return documents
  in index order, the order they were written, as OpenSearch does, instead of
  id order. InvenioRDM reads a record's versions this way and expects them in
  publication order (invenio-rdm-records' `test_invalidate_versions_pid` was
  flaky). The `_doc` sort values are now `[index, seq_no]`; a scroll started
  with an earlier version ends with a 400 error.
- An unescaped `!` inside a `query_string` word is the NOT operator, as in
  OpenSearch: `title:a!b` means `title:a NOT b`. It was rejected with 400;
  only a trailing `!` is a syntax error.

## 0.3.0 (2026-12-05)

- Breaking: requires `pg_search` 0.27.1 or later.
- Queries use pg_search's query syntax: single-field queries are `@@@` with
  `pdb.*` functions on the projection fields, `bool` queries SQL
  `AND`/`OR`/`NOT`, filters scored 0 with `pdb.const(0)`, boosts as
  `pdb.boost` casts. The `paradedb.*` query builders remain only where the
  syntax has no equivalent (`dis_max`, `constant_score` and boosts of compound
  queries, `should` beside `must`, `minimum_should_match` above 1), with the
  `pdb` queries nested via `paradedb.to_search_query_input`. Results and scores
  are unchanged.
- Tests check the query plans: which queries ParadeDB answers from its index
  (no row filters), Top K for sorted searches, the Aggregate Scan for facets.

## 0.2.1 (2026-12-05)

- The publication date facet (`date_histogram` on a `date_range` field, by
  year, quarter or month) is counted by ParadeDB from the range starts and
  ends per bucket, whatever the number of distinct dates: 1.8 s → 90 ms for
  100,000 records with day-precise dates, where the pair counting of 0.2.0
  fell back to SQL.
- Ranges whose start is after their end are rejected at indexing, as by
  OpenSearch.
- Benchmark against OpenSearch (`benchmark/`) and migration guide
  (`MIGRATION.md`).

## 0.2.0 (2026-12-05)

Faster searches, above all with a hosted database, where every statement is
a network round trip.

- Breaking: requires `pg_search` 0.27.0 or later.
- Sort columns: the fields of the application's sort options
  (`SEARCH_PARADEDB_SORT_FIELDS`) get typed, indexed columns, so ParadeDB
  returns the top hits of sorted searches from its index. Existing indices
  get them with `put_settings` on `index.paradedb.sort_fields` (see README).
- `date_histogram` on `date_range` fields (InvenioRDM's publication date
  facet) is counted by ParadeDB per distinct range and expanded into buckets.
- `terms` aggregations with `include`/`exclude` lists are pushed down.
- Fewer statements per search: the catalog is read once per transaction,
  aggregations without sub-aggregations that ParadeDB cannot evaluate take
  one statement, and the `pdb.agg` fallback savepoint costs no round trip.
  A records search with InvenioRDM's facets takes 4 statements instead of 19.
- Multi-index searches skip empty indices (RDM's records alias spans
  mapping versions v2-v7) and take each index's top hits separately.
- Opt-in `SEARCH_PARADEDB_UPDATE_EXTENSION` updates `pg_search` in the
  database at startup after the server was upgraded.
- Fix: a `range` aggregation without ranges failed in the SQL engine.

## 0.1.0 (2026-12-04)

Initial release: a ParadeDB (PostgreSQL `pg_search`, BM25) search backend
for InvenioRDM v14, selected with `SEARCH_BACKEND = "paradedb"`. It needs
the backend interface of the invenio-search fork
(`front-matter/invenio-search`, branch `feat/search-backends`).

- OpenSearch-compatible client facade: `indices.*` (create/delete/get,
  mappings, settings, aliases, legacy/composable/component templates),
  documents (`index`, `create`, `update`, `delete`, `get`, `mget`, `bulk`,
  external versioning) and search (`search`, `count`, `scroll`,
  `delete_by_query`). invenio-search's `invenio index` CLI works unchanged.
- Mappings become one table per index, with jsonb projection columns per
  analyzer and one BM25 index; all InvenioRDM v14 mappings are supported.
- Query DSL compiled to ParadeDB queries (term-level, full-text,
  `query_string` via luqum, `bool`, `multi_match`, date math, …), with SQL
  fallbacks for what ParadeDB cannot express on JSON fields.
- Aggregations, pushed down to ParadeDB (`pdb.agg`) where possible and
  evaluated in SQL otherwise (calendar `date_histogram`, `date_range`
  fields, `top_hits`, filters, …); covers RDM facets and invenio-stats.
- `percolate` queries for invenio-oaiserver's OAI-PMH sets.
- Python 3.11+; structlog is optional (extra `structlog`).

Known limitations: see the "Not supported" notes in DEVELOPMENT_PLAN.md
(highlighting, `simple_query_string`, geo, scripts, `composite` aggregations,
…).
