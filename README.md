# invenio-search-paradedb

A search backend for Invenio/InvenioRDM v14 that uses PostgreSQL with the
[ParadeDB](https://github.com/paradedb/paradedb) `pg_search` extension (BM25)
instead of OpenSearch.

**Status:** alpha (0.4.3). See [CHANGES.md](CHANGES.md) and [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md).

> **Needs the invenio-search fork.** invenio-search selects search backends
> through an interface that is not released yet (proposed upstream). Until it
> is, install invenio-search from the fork
> [front-matter/invenio-search](https://github.com/front-matter/invenio-search),
> branch `feat/search-backends`. With upstream invenio-search 3.x, loading
> the backend fails with `ModuleNotFoundError: invenio_search.backends`.

## Requirements

- Python 3.11 or later
- InvenioRDM v14 (invenio-base 2, invenio-db 2, Flask 3, SQLAlchemy 2)
- invenio-search with the backend interface (see above)
- PostgreSQL with the ParadeDB `pg_search` extension (0.27.1 or later; CI uses
  `paradedb/paradedb:0.27.1-pg18`), e.g. the `paradedb/paradedb` image or
  ParadeDB Cloud

No dependencies beyond those InvenioRDM v14 installs; structlog is optional.

## Installation

PyPI cannot express a dependency on a Git branch, so add the fork to the
instance's own project. With uv, in the instance's `pyproject.toml`:

```toml
[project]
dependencies = [
  "invenio-app-rdm[opensearch2]~=14.0",
  "invenio-search-paradedb>=0.2.0",
]

[tool.uv.sources]
invenio-search = { git = "https://github.com/front-matter/invenio-search", branch = "feat/search-backends" }
```

With pip:

```bash
pip install invenio-search-paradedb \
  "invenio-search[opensearch2] @ git+https://github.com/front-matter/invenio-search@feat/search-backends"
```

Then select the backend in `invenio.cfg` (or `INVENIO_SEARCH_BACKEND=paradedb`):

```python
SEARCH_BACKEND = "paradedb"
```

Search tables live in the application database (schema `search`) unless
`SEARCH_PARADEDB_DATABASE_URI` points elsewhere; the database needs
`pg_search` installed (`CREATE EXTENSION pg_search;`). Create the indices as
with OpenSearch:

```bash
invenio index init
invenio rdm-records custom-fields init
invenio communities custom-fields init
invenio rdm rebuild-all-indices
```

Moving an existing instance from OpenSearch: see the
[migration guide](MIGRATION.md), which also lists what is not supported.
Performance against OpenSearch: [benchmark](benchmark/README.md).

`invenio index check` reports the `pg_search` version. The `opensearch2`
extras stay: InvenioRDM modules build queries with opensearch-dsl, client-side
only; no OpenSearch server is needed.

## Commands

`invenio index …` (`init`, `destroy`, `check`, `create`, `delete`, `list`)
works as with OpenSearch. `invenio paradedb …` adds what only ParadeDB has:

| Command | What it does |
|---|---|
| `invenio paradedb status [--all]` | `pg_search`'s version in the database and on the server; the indices with their aliases, documents, size and index segments (`--all`: also empty ones) |
| `invenio paradedb update-extension` | `ALTER EXTENSION pg_search UPDATE` when the server has a newer `pg_search` (needs the extension's owner) |
| `invenio paradedb field-names [INDEX…] [--field F…]` | lets `exists` queries on text fields of existing indices run in ParadeDB: their documents list the text fields they have (`index.paradedb.field_names`, on by default for new indices); only documents containing the fields are written again |
| `invenio paradedb sort-fields [INDEX…] [--field F…]` | typed sort columns for existing indices (default: all indices, the sort options' fields) |
| `invenio paradedb missing SERVICE [--queue] [--limit N]` | records of a service (`records`, `communities`, `users`, …) that are not deleted but missing from its search index; `--queue` sends them to the indexing queue |

`missing` compares with what the service's `rebuild_index` would index: to
fill gaps after failed indexing, `invenio paradedb missing records --queue`
writes only the missing records, where `invenio rdm rebuild-all-indices`
writes all of them again.

## Development

```bash
uv sync --all-extras
docker compose up -d
export PARADEDB_TEST_URI=postgresql+psycopg2://invenio:invenio@localhost:5432/invenio
uv run pytest
uv run ruff check --fix . && uv run black .
```

See [TESTING.md](TESTING.md) for the test layers (execution paths, Hypothesis
properties, InvenioRDM suites, benchmarks) and how to run them.

## Logging

Logs go to the standard-library logger `invenio_search_paradedb`, so
InvenioRDM's logging configuration applies. With the optional `structlog`
extra (`pip install invenio-search-paradedb[structlog]`), structlog is used
instead.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `SEARCH_PARADEDB_DATABASE_URI` | `None` (uses `SQLALCHEMY_DATABASE_URI`) | Database holding search tables |
| `SEARCH_PARADEDB_SCHEMA` | `search` | Schema for document tables |
| `SEARCH_PARADEDB_MIN_EXTENSION_VERSION` | `0.27.1` | Minimum `pg_search` version |
| `SEARCH_PARADEDB_STRICT_QUERIES` | `True` | Raise on unsupported query DSL |
| `SEARCH_PARADEDB_SORT_FIELDS` | `None` (fields of all `*_SORT_OPTIONS`) | Fields new indices sort from typed, indexed columns, e.g. `["-created", "created"]` |
| `SEARCH_PARADEDB_UPDATE_EXTENSION` | `False` | Run `ALTER EXTENSION pg_search UPDATE` at startup when the database's extension is older than the server's library (needs extension owner or superuser) |
| `SEARCH_PARADEDB_FALLBACK` | `"warn"` | `"allow"`, `"warn"` or `"error"`: how search parts that run in SQL are reported (see below) |
| `SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES` | `True` | `False` rejects queries ParadeDB can't run itself, like OpenSearch's `search.allow_expensive_queries` |
| `SEARCH_PARADEDB_FALLBACK_MAX_ROWS` | `100000` | Aggregations computed in SQL over more matching documents are returned empty |
| `SEARCH_PARADEDB_FALLBACK_TIMEOUT` | `"10s"` | Aggregations computed in SQL that run longer are returned empty |

## SQL fallbacks

Most searches run inside ParadeDB: queries as Tantivy queries, sorted
searches with its Top K scan, aggregations with `pdb.agg`. What pg_search
can't express on JSON fields runs in SQL instead, so that InvenioRDM keeps
working:

- queries: `wildcard`, `regexp`, `range` on keywords or decimal numbers,
  case-insensitive `term`, join queries, and `exists` (or `field:*`) on text
  fields of indices created before 0.4.4 (see `invenio paradedb field-names`);
- aggregations: types and options `pdb.agg` doesn't support (e.g. `filters`,
  `top_hits`), all aggregations of a search whose query runs in SQL, and
  results ParadeDB refuses or can't give in full.

A condition checked on the documents ParadeDB found is cheap. Aggregations
computed in SQL read every matching document; over many documents that is
slow and takes memory on the database server. Therefore:

- `SEARCH_PARADEDB_FALLBACK = "warn"` (default) logs unexpected fallbacks
  (ParadeDB refused an aggregation, or its result was incomplete) at WARNING,
  once per process and cause; planned ones at DEBUG. `"allow"` logs all at
  DEBUG. `"error"` rejects every search that needs SQL with a 400 error, to
  find fallbacks in tests and development.
- `SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES = False` rejects queries that run
  in SQL, with OpenSearch's error message for `search.allow_expensive_queries`.
- Aggregations computed in SQL over more than
  `SEARCH_PARADEDB_FALLBACK_MAX_ROWS` matching documents, or running longer
  than `SEARCH_PARADEDB_FALLBACK_TIMEOUT`, are returned empty with a warning;
  the hits are still returned. A lower `statement_timeout` of the session is
  kept.

## Sorting

ParadeDB returns the top hits of a sorted search straight from its index only
when the sort is on a table column. Fields inside the JSON projections are
sorted by reading every matching document, which takes hundreds of
milliseconds for tens of thousands of hits. New indices therefore get a typed
column for each field in `SEARCH_PARADEDB_SORT_FIELDS` (by default, the fields
of the application's sort options) that the index maps as a date, number or
keyword, outside `nested` objects. The list is stored as the index setting
`index.paradedb.sort_fields`.

Indices created before get the columns without re-indexing, filled from the
stored documents. Each call locks its index's table until the columns are
filled (about 25 seconds per 40,000 documents), so update one index at a time:

```python
from flask import current_app
from invenio_search.proxies import current_search_client as client
from invenio_search_paradedb.backend import sort_option_fields

fields = sort_option_fields(current_app.config)
for name in client.indices.get("*"):
    client.indices.put_settings(
        index=name, body={"index.paradedb.sort_fields": fields}
    )
```

## License

MIT
