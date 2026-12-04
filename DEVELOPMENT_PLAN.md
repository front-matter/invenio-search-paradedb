# Development plan: invenio-search-paradedb

Goal: run InvenioRDM v14 with full-text search served by PostgreSQL + ParadeDB
(`pg_search`, BM25) instead of an OpenSearch cluster. The rest of InvenioRDM stays
unchanged.

## 1. Context and constraints

- **InvenioRDM v14** (released 2026-08-07): Python 3.14, PostgreSQL 15+,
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

- Schema `search` (configurable). There is one table per concrete index, for
  example `search."rdmrecords-records-record-v7.0.0"`, with these columns:
  - `id text primary key`
  - `version bigint` (external versioning, so `version_type=external_gte`
    semantics carry over)
  - `doc jsonb` (the full `_source`)
  - generated or expression columns for mapped fields where needed.
- One BM25 index per table, built from the OpenSearch mapping:
  - `text` → tokenised field (default/ICU tokenizer, analyzer best-effort)
  - `keyword` → raw/literal tokenizer (exact match, facets, sort)
  - `date`, `long`, `integer`, `float`, `boolean` → fast fields for ranges,
    sort and aggregations
  - `nested` / `object` → JSON field paths. Nested-query semantics have to
    be emulated (see risks).
- Alias registry table `search.aliases(alias, index_name, is_write_index)`.
  Searches against an alias expand to a `UNION ALL` over its member tables.
  Usually there is one member, so it's a plain table scan.
- `refresh`/`flush` are no-ops, because Postgres is transactional and ParadeDB
  indexes on commit.

## 3. Phases

### Phase 0: repository and dependencies (this commit)
- [x] `invenio-search-paradedb` skeleton: hatchling, uv, Python 3.14, ruff,
      black, pytest.
- [x] Dependencies: `invenio-base`, `invenio-db[postgresql]`,
      `invenio-search[opensearch2]` (DSL builder only), `structlog`.
- [x] `compose.yml` with ParadeDB and a GitHub Actions workflow with a ParadeDB
      service container.
- [x] Entry points: Flask extension and the `invenio_search.backends` group.
- [x] `pg_search` presence and version check (`extension.py`).
- [x] ParadeDB image pinned to `paradedb/paradedb:0.27.1-pg18` (PostgreSQL 18.7). The live tests pass against it.
- [ ] Create the GitHub repo `front-matter/invenio-search-paradedb` and push.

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
- [x] Committed on the fork's `feat/search-backends` branch. It is not pushed
      yet.
- [ ] Push the branch, then add
      `[tool.uv.sources] invenio-search = { git = …, branch = "feat/search-backends" }`
      here and run `uv lock`. Until then, test locally with
      `uv pip install -e ../invenio-search`.
- [ ] Open the upstream PR (phase 6).

In this package:
- [x] `ParadeDBBackend` implements the interface. It builds a
      `ParadeDBClient` from `SEARCH_PARADEDB_DATABASE_URI`, falling back to
      `SQLALCHEMY_DATABASE_URI`.
- [x] `ParadeDBClient` facade: `info` (reports `paradedb` and the installed
      `pg_search` version), `ping` and `cluster.health`. `invenio index check`
      passes against the live ParadeDB.

### Phase 2: index management (mapping → DDL)
- `MappingTranslator`: walk an OpenSearch 2 mapping JSON and emit
  `CREATE TABLE` and `CREATE INDEX … USING bm25 (…) WITH (key_field='id')`.
- Facade: `indices.create`, `exists`, `delete`, `get`, `put_alias`,
  `get_alias`, `update_aliases`, `put_mapping` (additive only, which rebuilds
  the BM25 index) and `refresh`/`flush` (no-op).
- Templates (`put_template`, `put_index_template`, component templates) are
  stored in a registry table and applied when a matching index is created.
  `invenio-stats` needs these for its monthly event indices.
- Fixtures: snapshot tests over the real v14 mappings (rdm-records,
  communities, users, vocabularies, requests, stats).

### Phase 3: documents and core search
- Facade: `index`, `create`, `get`, `delete`, `bulk` (NDJSON actions, per-item
  results, `errors` flag), `helpers.bulk` compatibility, `mget` and
  `delete_by_query`.
- `QueryTranslator` (JSON → SQLAlchemy `text()`/Core with bound parameters,
  never string-interpolated user input):
  - `match_all`, `ids`, `term(s)`, `range`, `exists`, `prefix`, `wildcard`
  - `bool` (must/should/filter/must_not, `minimum_should_match` including
    `MinShouldMatch("0<1")`)
  - `match`, `multi_match` (best_fields, cross_fields, boosts), `match_phrase`
  - `query_string` / `simple_query_string`. This is the main user-facing path.
    It is parsed with a Lucene-syntax parser into ParadeDB queries
    (`pdb.parse` or a structured equivalent).
  - `nested` and `function_score`, best-effort.
- Response shaping: `hits.total` (`track_total_hits`), `_source` includes and
  excludes, `sort` (including `_score` via `pdb.score`), `from`/`size`,
  `search_after`, `highlight` (`pdb.snippet`).
- `scroll`/`scan`, which the CLI rebuild and exports use: keyset pagination on
  `id` behind a server-side scroll-id table or a signed cursor.
- `count`, `info` and `cluster.health` (stubs).

### Phase 4: aggregations (facets and stats)
- `terms` (with `size`, `order`, `min_doc_count`), `filter`/`filters`,
  `nested`/`reverse_nested`, `range`, `date_histogram` (calendar intervals),
  `cardinality`, `sum`/`avg`/`min`/`max`, `top_hits`, and sub-aggregations.
  - First, plain SQL `GROUP BY` over the BM25-filtered rowset.
  - Then, ParadeDB fast-field aggregates where they apply.
- Check against `invenio-records-resources` facets and the `invenio-stats`
  aggregators/queries.

### Phase 5: InvenioRDM v14 integration
- Run the `invenio-app-rdm` v14 test suite with `SEARCH_BACKEND="paradedb"`
  and track pass rates per module.
- A demo instance: `invenio-cli` services file without OpenSearch, plus
  `invenio index init` and `rdm-records demo`. Check search UI, facets,
  communities, requests, users and stats.
- Performance: index 100k and 1M records, compare search latency against
  OpenSearch 2, and measure bulk throughput (target: reindex 1M records in
  under 1 hour).
- Documentation: migration guide (OpenSearch → ParadeDB, `invenio index
  init` + `rdm rebuild-all-indices`), a list of unsupported features, and
  configuration.

### Phase 6: release
- `invenio-search` backend PR upstream, or a Front Matter release until it's
  merged.
- `invenio-search-paradedb` 0.1.0 on PyPI.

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
| `invenio-search` change not accepted upstream | Maintain the fork; the change is small and confined to backend selection |

## 5. Dependency summary

| Package | Version | Why |
|---|---|---|
| invenio-base | >=2.3,<3 | Flask app factory, entry points |
| invenio-db[postgresql] | >=2.2,<3 | SQLAlchemy session/engine, psycopg driver |
| invenio-search[opensearch2] | >=3.1.3,<4 (later: fork with backends) | Extension, CLI, `dsl` query builder |
| structlog | >=25.1 | Structured logging |
| ParadeDB (server) | pg_search >=0.25, PostgreSQL 17/18 | BM25 search in Postgres |
