# Changes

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
- Opt-in `SEARCH_PARADEDB_UPDATE_EXTENSION` updates `pg_search` in the
  database at startup after the server was upgraded.
- `date_histogram` on `date_range` fields (InvenioRDM's publication date
  facet) is counted by ParadeDB per distinct range and expanded into buckets.
- Sort columns: fields of the application's sort options are sorted from
  typed, indexed columns, so ParadeDB returns the top hits from its index.
- Requires `pg_search` 0.27.0 or later.
- Python 3.11+; structlog is optional (extra `structlog`).

Known limitations: see the "Not supported" notes in DEVELOPMENT_PLAN.md
(highlighting, `simple_query_string`, geo, scripts, `composite` aggregations,
…).
