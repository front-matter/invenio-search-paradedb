# invenio-search-paradedb

A search backend for Invenio/InvenioRDM v14 that uses PostgreSQL with the
[ParadeDB](https://github.com/paradedb/paradedb) `pg_search` extension (BM25)
instead of OpenSearch.

**Status:** alpha (0.1.0). See [CHANGES.md](CHANGES.md) and [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md).

## Requirements

- Python 3.11 or later
- PostgreSQL with the ParadeDB `pg_search` extension (0.25 or later; CI uses
  `paradedb/paradedb:0.27.1-pg18`)

## Development

```bash
uv sync --all-extras
docker compose up -d
export PARADEDB_TEST_URI=postgresql+psycopg2://invenio:invenio@localhost:5432/invenio
uv run pytest
uv run ruff check --fix . && uv run black .
```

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
| `SEARCH_PARADEDB_MIN_EXTENSION_VERSION` | `0.25.0` | Minimum `pg_search` version |
| `SEARCH_PARADEDB_STRICT_QUERIES` | `True` | Raise on unsupported query DSL |
| `SEARCH_PARADEDB_UPDATE_EXTENSION` | `False` | Run `ALTER EXTENSION pg_search UPDATE` at startup when the database's extension is older than the server's library (needs extension owner or superuser) |

## License

MIT
