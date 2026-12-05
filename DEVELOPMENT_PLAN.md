# Development plan: invenio-search-paradedb

Goal: run InvenioRDM v14 with full-text search served by PostgreSQL + ParadeDB
(`pg_search`, BM25) instead of an OpenSearch cluster. The rest of InvenioRDM stays
unchanged.

## 1. Context and constraints

- **InvenioRDM v14** (released 2026-08-07): Python >= 3.9 according to its
  package metadata (this package needs >= 3.11), PostgreSQL 15+,
  OpenSearch 2.12+. It depends on `invenio-search>=3.0,<4`.
- **invenio-search 3.1.3** (upstream `master`) is a thin layer:
  - `engine.py` picks `opensearchpy`/`elasticsearch` at import time and exports
    `search`, `dsl`, `SearchEngine`.
  - `ext.py` (`_SearchState`) builds the client, loads mappings from
    `<module>/os-v2/…` folders, and creates and deletes indices, aliases and
    templates with `client.indices.*`.
  - `api.py` has `RecordsSearch(V2)`, which subclass `dsl.Search` and run
    queries through `current_search_client`.
- **Consumers.** About 40 modules in records-resources, rdm-records,
  communities, vocabularies and stats import `dsl` from `invenio_search.engine`.
  They build queries and aggregations as OpenSearch DSL objects. Indexing goes
  through `invenio-indexer` (`helpers.bulk`, `client.index`, `client.delete`).
  `invenio-stats` relies on aggregations such as `date_histogram`, `terms` and
  `cardinality`.

**Main design decision.** Rewriting every consumer to stop using
`opensearch-dsl` isn't realistic for v14. Instead:

1. `opensearch-dsl` stays as a pure client-side query *builder*. Its objects
   serialise to JSON with `to_dict()`, and no OpenSearch server is involved.
2. invenio-search gets a backend abstraction. Each backend provides a *client*
   that implements the subset of the `opensearchpy.OpenSearch` API that
   Invenio uses.
3. The ParadeDB backend translates the index and query JSON into PostgreSQL
   DDL and SQL with `pg_search`.

Later, a v15+ track could add a backend-neutral query API. That is out of
scope here.

## 2. Architecture

```
InvenioRDM modules ──dsl.Search(...).to_dict()──▶ current_search_client
                                                   │
invenio-search  ── backend registry (SEARCH_BACKEND, entry point
                   "invenio_search.backends") ─────┤
                                                   ├─ OpenSearchBackend (default, today's behaviour)
                                                   └─ ParadeDBBackend  (this package)
                                                        ├─ MappingTranslator: OS mapping → table + BM25 index DDL
                                                        ├─ QueryTranslator:   OS query JSON → SQL (pg_search ops)
                                                        ├─ AggTranslator:     OS aggs → GROUP BY / pdb aggregates
                                                        └─ ClientFacade:      search/count/index/bulk/get/delete,
                                                                              indices.*, cluster.health, info
```

### Storage model (per Invenio index)

These findings come from testing against pg_search 0.27.1 (phase 2):

- There is **one BM25 index per table**, which ParadeDB enforces. PostgreSQL
  allows **at most 32 index columns** (`INDEX_MAX_KEYS`). The RDM record
  mapping has more than 400 fields, so one indexed expression per field is not
  possible.
- Tokenizers are set by casts (`col::pdb.unicode_words('ascii_folding=true')`).
  `key_field` is deprecated: the first index column is the key.
- Text→timestamp casts and `jsonb_build_object` are not `IMMUTABLE`, so
  projections can't be computed inside index expressions.
- A `jsonb` column cast to `pdb.literal` is a *fast* JSON field. Term, range
  (numbers, and RFC 3339 dates detected from strings) and `exists` queries
  work on its sub-paths, for example `f_kw.stats.views`. Flat dotted keys
  (`{"a.b": 1}`) are addressed the same way as nested objects. Phrases do not
  match across array elements, like OpenSearch's `position_increment_gap`.
- Queries can override the query-time tokenizer
  (`paradedb.match(..., tokenizer => '{"type": "unicode_words", ...}')`),
  which is how `search_analyzer` is honoured.

The design that follows from this:

- Schema `search` (configurable) holds:
  - The catalog tables `_indices` (name, table, uuid, original mappings and
    settings), `_aliases` (alias, index, `is_write_index`, filter) and
    `_templates` (legacy, composable and component templates).
  - One table per concrete index, named after the index (shortened with a
    hash beyond 63 bytes), with these columns:
    - `id text primary key`
    - `version bigint`, used for `version_type=external_gte`
    - `seq_no bigint`
    - `doc jsonb`, the full `_source`
    - one `jsonb` **projection column per tokenizer**:
      - `f_kw` (`pdb.literal`) holds keyword, number, date, boolean, ip,
        `flat_object` and range bounds (`<path>.gte`/`<path>.lte`).
      - `f_<tokenizer>_<hash>` holds the text fields that share an analyzer.
- Projections are flat objects keyed by the full OpenSearch path
  (`{"metadata.title.keyword": "…"}`). They are computed in Python at write
  time by `IndexLayout.project()`, which handles:
  - multi-fields, `copy_to`, `ignore_above` and `enabled: false`
  - date normalisation to RFC 3339 UTC
  - number and boolean coercion
  - `dynamic` (strict, false, true) and `dynamic_templates`
- The v14 mappings need 2–4 projection columns per index. Columns for
  analyzers referenced by dynamic templates are created up front.
- One BM25 index per table:
  `USING bm25 (id, (f_kw::pdb.literal), (f_…::pdb.unicode_words(…)), …, seq_no, s_…)`.
- ParadeDB returns a sorted search's top hits from the index (Top K scan)
  only for table columns, not for paths inside JSON. The fields of the index
  setting `index.paradedb.sort_fields` (by default the fields of the
  application's `*_SORT_OPTIONS`) therefore also get a typed **sort column**
  `s_<min|max>_<hash>` (`timestamptz`, `numeric` or `text`) holding the
  document's smallest or largest value, as OpenSearch sorts multi-valued
  fields. `seq_no` is indexed for the tie-break. Sort columns share the
  32-column limit; the RDM record index gets 12. (0.2.0)
- Searches against an alias expand to its member tables (phase 3).
- `refresh`/`flush` are no-ops, because Postgres is transactional and ParadeDB
  indexes on commit.

## 3. Phases

### Phase 0: repository and dependencies (this commit)
- [x] `invenio-search-paradedb` skeleton: hatchling, uv, Python >= 3.11 (CI on
      3.11 and 3.14), ruff,
      black, pytest.
- [x] Dependencies: `invenio-base`, `invenio-db[postgresql]`,
      `invenio-search[opensearch2]` (DSL builder only). `structlog` is an
      optional extra, because InvenioRDM v14 doesn't ship it; without it,
      logs go to the standard-library logger `invenio_search_paradedb`.
- [x] `compose.yml` with ParadeDB and a GitHub Actions workflow with a ParadeDB
      service container.
- [x] Entry points: Flask extension and the `invenio_search.backends` group.
- [x] `pg_search` presence and version check (`extension.py`).
- [x] ParadeDB image pinned to `paradedb/paradedb:0.27.1-pg18` (PostgreSQL 18.7). The live tests pass against it.
- [x] Create the GitHub repo `front-matter/invenio-search-paradedb` and push. CI passes.

### Phase 1: backend abstraction in invenio-search (fork `front-matter/invenio-search`, branch `feat/search-backends`)
Target: the change is fully backward compatible and can be proposed upstream.
- [x] `invenio_search/backends/base.py`: a `SearchBackend` base class (bound
      to the app in `__init__`) with:
  - `name` and `capabilities` (for example `{"templates", "scroll", "pit"}`)
  - `build_client() -> client`
  - `mappings_subfolder(module) -> str` (replaces the hard-coded logic in
    `_get_mappings_module`)
  - `distribution` / `version` (of the client library, or for ParadeDB the
    minimum supported `pg_search`)
  - `cluster_info(client)` (defaults to reading `client.info()`) and
    `is_compatible(distribution, version)`, which take the *full* server
    version because `pg_search` is still 0.x
- [x] `invenio_search/backends/opensearch.py` holds today's logic, moved there
      from `ext._client_builder`, `ext._get_mappings_module` and the
      `index check` version rules.
- [x] New config `SEARCH_BACKEND = "opensearch"`, resolved via the
      `invenio_search.backends` entry-point group (a backend class is also
      accepted). Unknown names raise `UnknownSearchBackendError`.
- [x] `engine.py` is unchanged: it still exports `dsl`, `search`,
      `SearchEngine` and `SEARCH_DISTRIBUTION`. `SEARCH_DISTRIBUTION`
      describes the installed DSL/client library, not the active backend,
      because consumers use it to pick DSL dialects. The active backend is
      `current_search.backend`.
- [x] `_SearchState`: `client`, `cluster_version` and `cluster_distribution`
      delegate to the backend. Index, alias and template management keeps
      calling `client.indices.*`.
- [x] CLI: `invenio index check` uses `backend.is_compatible`.
- [x] Tests: the existing suite passes against OpenSearch 2.19.1 (plus
      black/isort/pydocstyle), and `tests/test_backends.py` adds a dummy
      backend.
- [x] Pushed to the fork's `feat/search-backends` branch. This package pins it
      with `[tool.uv.sources]`, and `uv.lock` records the commit. Run
      `uv lock --upgrade-package invenio-search` after pushing to the branch.
- [x] Open the upstream PR (phase 6):
      [inveniosoftware/invenio-search#251](https://github.com/inveniosoftware/invenio-search/pull/251).

In this package:
- [x] `ParadeDBBackend` implements the interface. It builds a
      `ParadeDBClient` from `SEARCH_PARADEDB_DATABASE_URI`, falling back to
      `SQLALCHEMY_DATABASE_URI`.
- [x] `ParadeDBClient` facade: `info` (reports `paradedb` and the installed
      `pg_search` version), `ping` and `cluster.health`. `invenio index check`
      passes against the live ParadeDB.

### Phase 2: index management (mapping → DDL)
- [x] `analysis.py`: maps OpenSearch built-in and custom analyzers and
      normalizers to ParadeDB tokenizers. Covered: lowercase, asciifolding,
      edge_ngram/ngram (filter or tokenizer), stemmer, stop, keyword,
      whitespace, simple and ICU. Lossy cases (char filters, shingles,
      `preserve_original`) are reported as warnings.
- [x] `mapping.py`: `translate()` turns a mapping into an `IndexLayout` (field
      specs with kind, column, index/search tokenizer and nested path), and
      `IndexLayout.project()` computes projections and new dynamic mappings.
- [x] `templates.py`: settings normalisation, strict (put_mapping) and
      overriding (template) mapping merges, template resolution (the
      highest-priority composable template with its components, otherwise
      legacy templates by `order`).
- [x] `catalog.py` + `ddl.py`: catalog bootstrap (advisory lock), name
      resolution (wildcards, comma lists, aliases), quoted identifiers, bound
      parameters only.
- [x] Facade `indices.*`:
  - `create` (applies templates), `delete`, `exists`, `get`
  - `get_mapping`, `get_field_mapping`, `put_mapping` (additive only;
    reprojects only the rows that contain the new fields, adds a column and
    rebuilds the BM25 index for a new analyzer)
  - `get_settings`, `put_settings`, `refresh`/`flush` (no-op)
  - `put_alias`, `get_alias`, `exists_alias`, `delete_alias`, `update_aliases`
  - legacy and composable templates, plus `cluster.*_component_template`
- [x] opensearch-py behaviour: `NotFoundError`/`RequestError` with
      OpenSearch-shaped bodies, `ignore=[…]`, transport kwargs accepted.
- [x] Tests:
  - all 43 v14 `os-v2` mappings and templates as fixtures, with snapshot
    tests (`UPDATE_SNAPSHOTS=1` to regenerate)
  - every v14 mapping created in live ParadeDB
  - every emitted tokenizer cast accepted by ParadeDB
  - invenio-search's own `invenio index init`/`destroy` CLI running unchanged
    against ParadeDB
- Known gaps (tracked in the risks table): `geo_point`/`geo_shape` and
  `percolator` are not indexed, data streams are plain indices, and `join`
  fields are indexed as keywords (`<field>.name`, `<field>.parent`).

### Phase 3: documents and core search
Findings from pg_search 0.27.1 that shaped the design:
- `paradedb.*` query builders (`boolean`, `term`, `term_set`, `range`,
  `match` with a query-time `tokenizer`, `phrase_prefix`, `fuzzy_term`,
  `disjunction_max`, `const_score`, `boost`, `exists`, `parse_with_field`)
  nest as `searchqueryinput`. An OpenSearch query becomes one
  `id @@@ <expr>`, scored natively.
- Some things don't work on JSON sub-fields:
  - `regex` finds nothing.
  - `exists` needs a fast (literal) field.
  - Float values match neither `numrange` nor `double` terms.
  - The query parser crashes on some float ranges.
  - Integer ranges need `int8range`.
- Plain SQL predicates combined with `@@@` run as heap filters inside the
  ParadeDB scan (top-K is kept), and `@@@` works inside SQL `OR`/`NOT`. It
  does not work inside other expressions (`(… @@@ …)::int`).
- `paradedb.score()` fails if PostgreSQL folds an outer `WHERE` into the
  scan. Wrapped queries use a `MATERIALIZED` CTE.

Since 0.3.0 (pg_search 0.27.1): queries use pg_search's query syntax. A
single-field query is `(t."f_kw" ->> 'path') @@@ pdb.term(…)` (also
`pdb.match` with a query-time tokenizer and `conjunction_mode`, `pdb.phrase`
with `::pdb.slop(n)`, `pdb.phrase_prefix`, `pdb.fuzzy_term`, `pdb.range`,
`pdb.term_set`, `pdb.exists`); `bool` queries are SQL `AND`/`OR`/`NOT`, which
ParadeDB plans as one scored Tantivy query (scores identical to
`paradedb.boolean`); filters are scored 0 with `::pdb.const(0)` and boosts are
`::pdb.boost(n)` casts. The syntax has no `dis_max`, `constant_score` or boost
of compound queries, no optional `should` beside `must` and no
`minimum_should_match` above 1: those stay `paradedb.*` trees, with the `pdb`
leaves nested through `paradedb.to_search_query_input(field, query)`. JSON
paths work with flat dotted keys for queries, but `pdb.snippet` returns
nothing for them, so highlighting would need nested projections or a Python
highlighter. `tests/test_pushdown.py` checks the plans: no row filters for the
pushed-down query types, Top K and Aggregate Scan for an RDM search, and the
known SQL fallbacks (regex and wildcards, float and keyword ranges, `exists` on
text fields, case-insensitive terms).

Done:
- [x] `query.py`: the `QueryCompiler` turns the query DSL into a node made of a
      ParadeDB expression AND an SQL predicate on the projection columns.
      Supported queries:
  - `match_all`/`match_none`, `term` (typed per field kind; normalizers are
    applied to query values), `terms`, `ids`, `range` (date math, `format`,
    `time_zone`, `relation` for range fields), `exists` (also on objects)
  - `prefix`, `wildcard`, `regexp`, `fuzzy`, `case_insensitive`
  - `match` (operator, fuzziness, `minimum_should_match`, `analyzer`,
    `search_analyzer`), `match_phrase` (slop), `match_phrase_prefix`,
    `match_bool_prefix`
  - `multi_match` (best/most/cross_fields, phrase, phrase_prefix,
    bool_prefix, field wildcards and boosts, `index.query.default_field`)
  - `bool` (all of OpenSearch's `minimum_should_match` forms), `dis_max`,
    `constant_score`
  - best effort: `function_score`, `boosting`, `nested` (flattened)
  - The SQL fallback covers float ranges, keyword ranges, regex and wildcard
    patterns, text `exists` and mixed `should` clauses.
  - Unsupported queries raise 400 (`SEARCH_PARADEDB_STRICT_QUERIES`) or are
    ignored with a warning.
- [x] `lucene.py`: `query_string` is parsed with luqum (as
      invenio-records-resources does) into query DSL: fields and field
      groups, AND/OR/NOT/+/-, the default operator, phrases with slop, fuzzy,
      wildcards, regex, ranges (`[a TO b}`, `>=x`), boosts, `_exists_`,
      escapes and object-field expansion.
- [x] `datemath.py`: `now-1d/d`, `||` anchors, rounding by direction, partial
      dates rounded up for `gt`/`lte`, time zones.
- [x] `documents.py`:
  - `index`, `create`, `update` (doc, upsert, noop), `delete`, `get`,
    `get_source`, `exists`, `mget`, and `bulk` (NDJSON, lists,
    `helpers.bulk`/`streaming_bulk`)
  - external/external_gte versions, `if_seq_no`, alias write indices
  - auto-creating missing indices from templates
  - dynamic mapping persisted in the same transaction
  - Rows are locked in id order, so concurrent bulk requests don't
    deadlock.
- [x] `search.py`:
  - `search` (`size`/`from`, the 10,000 result window, `sort` with
    mode/missing/unmapped_type and epoch-millis date sort values,
    `search_after`, `_source` filtering, `version`, `seq_no_primary_term`,
    `track_total_hits` with a capped count, `min_score`, `post_filter`,
    `q`)
  - multi-index search over `UNION ALL`, and alias filters
  - `count`, `delete_by_query`, `scroll`/`clear_scroll` (`_scrolls` table;
    `_doc` scans page by keyset)
- [x] Tests: about 230 new tests. They cover every query type against a live
      corpus, the write semantics, an RDM record on the real v14 mapping
      (RDM search, facet filters, sort options), and invenio-search's
      `RecordsSearchV2` and opensearch-dsl `Search`/`scan`.
- Added later: `percolate` (stored queries matched by inserting the
  documents in a savepoint that is rolled back; OAI-PMH sets), `has_child`,
  `has_parent`, `parent_id` and `inner_hits` (requests and their events).
- Not done (yet): `highlight` (ignored), `simple_query_string`, `collapse`,
  `suggest`, scripts, `terms` lookup, geo queries.

### Phase 4: aggregations (facets and stats)
What the v14 modules request:
- **RDM facets:** `terms`; nested `terms` (`NestedTermsFacet`, and
  `CombinedTermsFacet` with a regex `include`); `date_histogram` on the
  `date_range` field `publication_date_range` (`calendar_interval: year`,
  `min_doc_count: 0`, `hard_bounds`); `sum`/`cardinality` community metrics;
  `terms` on `type.id` in vocabularies
- **invenio-stats:** `terms` with partitioned `include`; `top_hits` (size 1,
  sorted, `_source` needed); `cardinality`; `sum`; `max`; `date_histogram`
  with the legacy `interval`

pg_search 0.27 has `pdb.agg(jsonb)`, Tantivy's Elasticsearch-style
aggregations on fast fields, run as a ParadeDB Aggregate Scan:
- **Works:** `terms` (`size`, `order`, regex `include`/`exclude`,
  `missing`), `range`, `histogram`, the metrics, and sub-aggregations.
- **Gaps:** `calendar_interval` is unsupported. Date values come back as µs
  since 2000-01-01. Missing values appear as a `null` bucket. Normalized
  keywords give raw keys. `top_hits` can't return `_source` or sort on
  keywords. `filter` expects ParadeDB's query JSON. Queries with `EXISTS`
  heap filters are refused.

Done:
- [x] `aggs.py` chooses a strategy per top-level aggregation:
  - **ParadeDB pushdown** for single-index trees of terms/range/histogram/
    metrics on fast fields, when the query has no SQL predicates. Results are
    fixed up to OpenSearch's format: the `null` bucket is dropped (one extra
    bucket is fetched to make up for it), date values are converted, range
    keys and empty range buckets are filled in.
  - **SQL engine** for everything else. The matched documents are
    materialized once (only the aggregated values). Each bucket level is a
    temp table of `(row, parent keys…, key)`; metrics are `GROUP BY`
    queries. It supports: `terms` (include as regex, list or partition,
    exclude, missing, order by `_count`/`_key`, normalized keys);
    `date_histogram` (calendar and fixed intervals, legacy `interval`,
    `time_zone` (offsets as intervals), `format`, `min_doc_count` 0 gap
    filling, `hard_bounds`/`extended_bounds`, `date_range` fields counted in
    every overlapping bucket); `histogram`; `range`/`date_range`;
    `filter`/`filters`; `missing`; `nested`/`reverse_nested`; `sum`, `avg`,
    `min`, `max`, `value_count`, `cardinality`, `stats`, `percentiles`;
    `top_hits` (sort, `_source`); multi-index aggregations.
  - A refused pushdown falls back to SQL (savepoint).
  - Since 0.2.0:
    - `terms` with `include`/`exclude` lists is pushed down; ParadeDB matches
      list entries as exact values, like OpenSearch.
    - `date_histogram` on a `date_range` field (RDM's publication date
      facet), for calendar years, quarters and months: ParadeDB counts the
      range starts and the range ends per bucket (`range` aggregations over
      the bucket boundaries from 1900 to 2100). A range overlaps a bucket if
      it starts before the bucket's end and doesn't end before its start, so
      a bucket's count is the starts before its end minus the ends before its
      start. This needs one closed range per document: ranges with
      `gte > lte` are rejected at indexing (as by OpenSearch), and documents
      with open or several ranges are marked (`<field>.irregular`). Marked
      documents, dates outside the span, or other intervals leave it to the
      SQL engine. (The first version, nested `terms` on (start, end) pairs,
      fell back to SQL beyond 10,000 distinct dates.)
    - SQL-engine bucket aggregations without sub-aggregations are counted in
      one statement (a `MATERIALIZED` CTE of the matched rows, grouped per
      distinct value combination), without temp tables.
- [x] Aggregations see the query and alias filters, but not `post_filter`
      (invenio-records-resources applies selected facets as `post_filter`).
- [x] Tests: every pushable aggregation runs both ways and must give
      identical results. Also covered: the RDM facet set on the real v14
      record mapping, and the StatAggregator and stats-query request shapes.
- First numbers (20k docs, laptop): bulk indexing ~2,000 docs/s; facets with
  pushdown ~70 ms; the same facets through the SQL engine 270–480 ms; plain
  search ~67 ms. Current numbers: phase 5, performance.
- Not supported: `composite`, `significant_terms`, `geo_*`, pipeline
  aggregations, scripts, `global`, terms ordered by a sub-aggregation in the
  SQL engine.
  A `date_histogram` on a range field with several ranges per document
  fails in the SQL engine.

### Phase 5: InvenioRDM v14 integration
- [x] Test suites of the v14 modules with `SEARCH_BACKEND="paradedb"`
      (`integration/`, per-module environments), with OpenSearch 2.19 as the
      baseline. Results (2026-12-05):
      [`integration/results/summary.md`](integration/results/summary.md).
      Eleven of fourteen modules are within 1–2 percentage points of the
      baseline; app-rdm fails identically on OpenSearch (test environment).
      Known causes of the remaining gaps:
  - invenio-stats (19 errors): deleting templates by wildcard (`*`) returns
    404 when none match; the tests' cleanup stops there.
  - invenio-users-resources: 12 errors from a mapping conflict on the
    `domains` index (`org` merged as nested and as a plain field); 3
    failures because e-mail addresses are split into words differently.
  - invenio-audit-logs (4): data streams need `@timestamp` mapped
    automatically, as OpenSearch does.
  - invenio-requests (2): scripted `update_by_query` is not implemented.
  - invenio-rdm-records (6), vocabularies (6), communities (2): not yet
    analysed.
- [x] Demo instance: [invenio-rdm-starter](https://github.com/front-matter/invenio-rdm-starter)
      (`main`), at demo.front-matter.de with ParadeDB Cloud as the
      application and search database. Lessons, now in MIGRATION.md:
  - `SEARCH_BACKEND` must be set for every process (workers indexed into
    OpenSearch otherwise).
  - `custom-fields init` before the re-index (dynamic mapping makes custom
    fields text, and facets on them fail).
  - Search shares invenio-db's connection pool (one pool per process), with
    `pool_pre_ping`/`pool_recycle` for a hosted database.
  - Each statement is a network round trip (7 ms there): 0.2.0 cut a
    records search with facets from 19 statements to 4.
  - A rebuild during connection resets lost two thirds of the records:
    failed bulk requests are acknowledged and not retried. Re-index the
    missing ids (MIGRATION.md).
  - The statistics indices exist only after the first aggregation; until
    then every record indexing logs two warnings.
- [x] Performance against OpenSearch 2.19 with 100,000 records:
      [`benchmark/README.md`](benchmark/README.md). 1M records: not run yet.
- [x] Documentation: [MIGRATION.md](MIGRATION.md) (OpenSearch → ParadeDB,
      switching back, upgrades, differences and unsupported features),
      installation and configuration in the README.

### Phase 6: release
Decision (2026-12-04): release on PyPI only after the backend interface is in
an upstream invenio-search release, because PyPI packages can't depend on a
git branch. Revised (2026-12-05): 0.2.0 was published with the fork
requirement documented instead (README, MIGRATION.md); instances add the fork
to their own `[tool.uv.sources]`, as invenio-rdm-starter does.

- [x] 0.1.0 in the repository (`CHANGES.md`); not published.
- [x] Upstream PR
      [inveniosoftware/invenio-search#251](https://github.com/inveniosoftware/invenio-search/pull/251)
      (feature + docs; upstream CI passed on Python 3.11, 3.14 and 3.15).
      Closed for now (2026-12-04), to be reopened later.
- [x] 0.2.0 tagged and published on PyPI (2026-12-05); invenio-rdm-starter
      installs it from PyPI.
- [ ] PR merged and released upstream. Then raise the invenio-search
      dependency to that release, drop `[tool.uv.sources]` and the fork
      notes, and release.

## 4. Risks and open questions

| Risk | Mitigation |
|---|---|
| Lucene `query_string` syntax coverage (fields, wildcards, fuzzy, ranges, boosts) | Dedicated parser with a large parametrised test table taken from real RDM queries; strict mode errors on unsupported syntax |
| `nested` query semantics (all conditions on the same nested object) | Store nested arrays as JSON; emulate with `jsonb_path_exists`/`EXISTS (SELECT … FROM jsonb_array_elements)` filters; accept slower path |
| Analyzers (ICU, edge-ngram for autocomplete in vocabularies) | Map to ParadeDB tokenizers (`ngram`, `icu`, `stemmer`); list differences in docs |
| Relevance differs from OpenSearch | Acceptable; document it. BM25 parameters are close |
| Aggregation performance on large tables (stats) | Fast fields, partial indexes, materialised rollups for stats if needed |
| Search load on the primary DB | `SEARCH_PARADEDB_DATABASE_URI` can point at a read replica or a dedicated ParadeDB |
| ParadeDB API churn (pre-1.0) | Pin a minimum version, check it at startup, run CI against a pinned image |
| `percolator` fields (OAI-PMH sets in invenio-oaiserver) are not indexed | Phase 3/5: evaluate set queries in SQL at harvest time, or store set queries and match on write |
| `geo_point`/`geo_shape` (record locations) are not indexed | Not used by default RDM search; document. Could use PostGIS columns later |
| Analysis differences: `char_filter` (`strip_special_chars`), `preserve_original`, shingles for `search_as_you_type` | Warnings at translation time; compare autocomplete results in phase 5 |
| Data streams (audit logs, job logs) | A data stream is a plain index created from the template on first write |
| Catalog lookups on every request (indices, aliases) | Done: cached per process, keyed by the `_meta` version and `xmin`, and read once per transaction |
| Network round trips to a hosted database (each statement 5–10 ms) | Done (0.2.0): a search takes 3 statements, with InvenioRDM's facets 4; run the application in the database's region |
| Sort columns and analyzer columns share PostgreSQL's 32-column index limit | Sort columns beyond the limit are skipped with a warning (the sort then reads the documents); RDM records need 15 |
| Tantivy's bucket limit (65,000 per query) for pushed-down aggregations, e.g. many distinct publication date ranges | A refused aggregation falls back to the SQL engine: slower, still correct |
| ParadeDB may retire the `paradedb.*` query builders in favour of the `@@@`/`pdb.*` operator syntax (as `sqlalchemy-paradedb` uses) | Done for leaves and plain `bool` (0.3.0); `dis_max`, `constant_score`, compound boosts and `minimum_should_match` > 1 still need `paradedb.*`, as the new syntax has no equivalent in 0.27.1 |
| `nested` queries use flattened semantics | Evaluate inner queries per nested object in SQL (`jsonb_path_exists`) if RDM needs it; only `domains.org` is nested in v14 |
| Scores differ for clauses evaluated in SQL (mixed `should`/`must_not`) | Only filters and rare patterns take this path; full-text clauses stay in ParadeDB |
| `invenio-search` change not accepted upstream | Maintain the fork; the change is small and confined to backend selection |

## 5. Dependency summary

| Package | Version | Why |
|---|---|---|
| invenio-base | >=2.3,<3 | Flask app factory, entry points |
| invenio-db[postgresql] | >=2.2,<3 | SQLAlchemy session/engine, psycopg driver |
| invenio-search[opensearch2] | >=3.1.3,<4, from the fork with the backend interface | Extension, CLI, `dsl` query builder |
| Flask, SQLAlchemy, opensearch-py | >=3,<4; >=2.0,<2.1; >=2,<3 | Imported directly; the versions InvenioRDM v14 installs |
| luqum | >=1.0 | Lucene query parser for `query_string`; invenio-records-resources depends on it too |
| structlog (optional extra `structlog`) | >=25.1 | Structured logging. InvenioRDM v14 doesn't ship it, so it's optional; the default is the standard-library logger `invenio_search_paradedb` |
| ParadeDB (server) | pg_search >=0.27.1, PostgreSQL 17/18 | BM25 search in Postgres |
