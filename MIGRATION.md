# Migrating InvenioRDM from OpenSearch to ParadeDB

This guide moves an InvenioRDM v14 instance from OpenSearch to
invenio-search-paradedb, where search runs in PostgreSQL with the ParadeDB
`pg_search` extension. Records, files and the rest of the database are not
touched: only the search indices are rebuilt, from the records in PostgreSQL,
as after any OpenSearch re-index.

Plan for a maintenance window: search results are incomplete until the
re-index has finished. The backend indexes about 1,000 documents per second
on a laptop (OpenSearch: about 5,000); loading and serialising the records
adds to that, and a hosted database adds network time (see
[Performance](#performance)).

## What changes

- Search, facets and sorting are served by PostgreSQL. No OpenSearch server is
  needed; InvenioRDM modules keep building queries with opensearch-dsl, which
  works client-side only.
- The search indices are tables in the schema `search` (configurable) of the
  application database, or of a separate database.
- `invenio index …` commands work as before: `init`, `destroy`, `check`,
  `create`, `delete`, `list`.

## Requirements

- InvenioRDM v14, Python 3.11 or later.
- PostgreSQL with `pg_search` 0.27.1 or later: the `paradedb/paradedb` image
  (for example `paradedb/paradedb:0.27.1-pg17`), ParadeDB Cloud, or the
  extension installed into your own PostgreSQL. Check with
  `SELECT extversion FROM pg_extension WHERE extname = 'pg_search';`.
- invenio-search with the backend interface. It is not in an invenio-search
  release yet, so install it from the fork
  [front-matter/invenio-search](https://github.com/front-matter/invenio-search),
  branch `feat/search-backends` (see [Installation](README.md#installation)).

## Steps

### 1. Install

Add `invenio-search-paradedb` and the invenio-search fork to the instance's
dependencies. With uv (`pyproject.toml`):

```toml
[project]
dependencies = [
  "invenio-app-rdm[opensearch2]~=14.0",
  "invenio-search-paradedb>=0.2.0",
]

[tool.uv.sources]
invenio-search = { git = "https://github.com/front-matter/invenio-search", branch = "feat/search-backends" }
```

Keep the `opensearch2` extra: it provides the query builder.

### 2. Prepare the database

Install the extension in the database that will hold the search tables. This
needs a superuser or the database owner:

```sql
CREATE EXTENSION IF NOT EXISTS pg_search;
```

The `paradedb/paradedb` image installs it in `POSTGRES_DB` on first start.
A database keeps the extension version it was created with when the server is
upgraded; see [Upgrading pg_search](#upgrading-pg_search).

By default the search tables live in the application database
(`SQLALCHEMY_DATABASE_URI`), which then needs `pg_search`. To keep them apart,
for example on a dedicated ParadeDB server or a read replica set up for it, set
`SEARCH_PARADEDB_DATABASE_URI`.

### 3. Configure every process

Select the backend in `invenio.cfg` or the environment, for **every** process
that touches search: web, Celery workers, Celery beat and CLI. A worker left on
OpenSearch keeps indexing records into OpenSearch, and they never appear in
ParadeDB.

```python
SEARCH_BACKEND = "paradedb"  # INVENIO_SEARCH_BACKEND=paradedb
```

| Setting | Default | |
|---|---|---|
| `SEARCH_PARADEDB_DATABASE_URI` | `None` (application database) | Database of the search tables |
| `SEARCH_PARADEDB_SCHEMA` | `search` | Schema of the search tables |
| `SEARCH_PARADEDB_SORT_FIELDS` | `None` (fields of all `*_SORT_OPTIONS`) | Fields sorted from indexed columns |
| `SEARCH_PARADEDB_UPDATE_EXTENSION` | `False` | Update `pg_search` in the database at startup |
| `SEARCH_PARADEDB_STRICT_QUERIES` | `True` | Reject unsupported query DSL with 400 |
| `SEARCH_PARADEDB_MIN_EXTENSION_VERSION` | `0.27.1` | Minimum `pg_search` version |

Search shares invenio-db's connection pool when it uses the application
database. For a hosted database (ParadeDB Cloud, a managed PostgreSQL), let the
pool replace connections that were dropped while idle:

```python
SQLALCHEMY_ENGINE_OPTIONS = {
    "pool_pre_ping": True,
    "pool_recycle": 300,
    "connect_args": {
        "options": "-c timezone=UTC",  # what invenio-db sets by default
        "keepalives": 1,
        "keepalives_idle": 30,
    },
}
```

Remove the `SEARCH_HOSTS` and OpenSearch credentials only after the
migration, so that you can switch back.

### 4. Create the indices and re-index

With the new configuration deployed, and Celery workers and beat running:

```bash
invenio index check          # pg_search version
invenio index init           # create the indices, aliases and templates
invenio rdm-records custom-fields init
invenio communities custom-fields init
invenio rdm rebuild-all-indices
```

- Run the `custom-fields init` commands **before** the re-index. Otherwise
  the custom fields (for example `custom_fields.journal:journal.title`) are
  mapped dynamically when the first record arrives, as text, and facets on
  them fail with "Text fields are not optimised for operations that require
  per-document field data".
- `invenio index init` stops at indices that already exist, for example after
  an interrupted attempt. Start again with `invenio index destroy
  --yes-i-know`, then `init`.
- `rebuild-all-indices` queues the records; the Celery beat task
  `manage_indexer_queues` sends them to the workers. Search is complete when
  the queues are empty. `invenio paradedb status` lists the documents per
  index; `invenio paradedb missing records` counts the records still missing
  (also `communities`, `users`, …), and with `--queue` queues them again, for
  example after workers failed.

### 5. Clear the cache

invenio-vocabularies caches vocabulary lists in Redis. Lists read while the
indices were empty stay empty, and record pages fail with
`VocabularyItemNotFoundError` until the cache expires. Clear it:

```bash
invenio shell --no-term-title -c "from invenio_cache import current_cache; current_cache.clear()"
```

### 6. Check, then retire OpenSearch

Search the records, a community, the requests and the users in the
administration panel, and look at the facets and the statistics. Then remove
OpenSearch and its configuration.

## Switching back

Set `SEARCH_BACKEND = "opensearch"` (the default) for every process and
re-index into OpenSearch (`invenio index init`, `invenio rdm
rebuild-all-indices`). To remove the search tables:

```sql
DROP SCHEMA search CASCADE;
```

## Upgrading pg_search

When the server gets a newer `pg_search` (a new ParadeDB image, a ParadeDB
Cloud release), each database keeps the extension version it was created with
until it runs `ALTER EXTENSION pg_search UPDATE;`, and ParadeDB Cloud's
dashboard hides index details until then. With
`SEARCH_PARADEDB_UPDATE_EXTENSION = True`, each process does this at startup
when the versions differ; `invenio paradedb update-extension` does it on
demand, and `invenio paradedb status` shows both versions. The database user
must own the extension (on ParadeDB Cloud, ask its support otherwise). Check the
`pg_search` release notes for whether BM25 indexes need `REINDEX`.

## Upgrading to invenio-search-paradedb 0.4.4

`exists` queries (and `field:*` in query strings) on text fields run in SQL
over every matching document, which can exceed the database's
`statement_timeout` on large result sets. Indices created with 0.4.4 avoid
this: each document lists the text fields it has
(`index.paradedb.field_names`). For existing indices, list the fields you
query this way; only the documents containing them are written again:

```bash
invenio paradedb field-names --field metadata.funding.funder.name
invenio paradedb field-names           # all text fields: every document
```

Writing many documents produces WAL in proportion; on a small hosted
database, start with the fields you need. Use 0.4.5 or later: 0.4.4 wrote
all documents in one transaction, which ran a ParadeDB Cloud server out of
memory; 0.4.5 writes batches of 500, each in its own transaction, and
switches the setting on afterwards. Searches and writes go on meanwhile.

## Upgrading from invenio-search-paradedb 0.1

0.2.0 sorts the fields of the application's sort options from typed, indexed
columns. New indices get them when created; existing indices get them, filled
from the stored documents, with:

```bash
invenio paradedb sort-fields
```

Each index is locked while its columns are filled (about 25 seconds per
40,000 documents locally), so run it at a quiet time. Running it again does
nothing.

## Performance

See the benchmark in [`benchmark/README.md`](benchmark/README.md). In
production:

- Each SQL statement is a round trip to the database. A records search with
  InvenioRDM's facets takes 4 statements; at 7 ms per round trip (a hosted
  database in another data centre) that is about 30 ms before any work is
  done. Run the application close to the database.
- Searches and indexing use the database's connections and CPU. Watch
  `max_connections` (each process opens up to 15 connections by default);
  `SEARCH_PARADEDB_DATABASE_URI` moves search to a separate server.

## Differences from OpenSearch

Supported: the query DSL that InvenioRDM v14 uses (term-level and full-text
queries, `query_string`, `bool`, `multi_match`, `nested`, date math, joins,
`percolate`), aggregations for its facets and statistics, sorting,
`search_after`, scroll, `delete_by_query`, bulk indexing with external
versions, aliases and index templates.

Not supported, or different:

- **Queries:** `highlight` (ignored), `simple_query_string`, `collapse`,
  `suggest`, script queries and sorts, `terms` lookup, geo queries. With
  `SEARCH_PARADEDB_STRICT_QUERIES = True` (default) unsupported queries
  fail with 400; with `False` they are dropped with a warning, which may
  broaden results.
- **`nested` queries** match across the objects of a nested array
  (flattened), not within one object. In v14 only `domains.org` is nested.
- **Aggregations:** `composite`, `significant_terms`, `geo_*`, pipeline
  aggregations, scripts, `global`.
- **APIs:** `update_by_query`, `reindex`, `msearch`, point in time, `explain`,
  `analyze`, `termvectors`, snapshots and the `_cat` APIs are not implemented.
- **Mappings:** `geo_point`/`geo_shape` are not indexed; data streams are
  plain indices; at most 30 analyzer and sort columns per index.
- **Analysis:** analyzers map to ParadeDB tokenizers; character filters
  (such as RDM's `strip_special_chars`), `preserve_original` and shingles are
  not supported. Index creation logs these as warnings.
- **Relevance:** BM25 as in OpenSearch, but scores and the order of equally
  relevant hits can differ.
- **Settings** such as shards, replicas and refresh intervals are stored
  and ignored. `refresh` is a no-op: committed documents are searchable
  immediately.
