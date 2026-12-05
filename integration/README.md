# Integration: InvenioRDM v14 test suites on ParadeDB

Runs the test suites of the InvenioRDM v14 modules (invenio-app-rdm 14.0.7
and its module versions) with `SEARCH_BACKEND = "paradedb"`. The same suites
can be run against OpenSearch 2.19 as a baseline, so that failures caused by
the environment (S3, CSRF in the test setup, …) can be told apart from
failures of the backend.

```bash
docker compose up -d                          # ParadeDB (records + search DB)
docker compose -f integration/compose.yml up -d   # Redis, RabbitMQ, OpenSearch
# OpenSearch is needed for ParadeDB runs too: some module tests (invenio-indexer's
# CLI test, invenio-oaiserver's fixtures) talk to it directly.
cd integration
uv sync
uv run python run.py invenio-records-resources                     # ParadeDB
uv run python run.py --backend opensearch invenio-records-resources  # baseline
uv run python run.py all
```

The environment is a separate uv project (pytest-invenio needs pytest < 9).
It installs the package from `..` (editable) and the invenio-search fork with
the backend interface. Modules are cloned at their v14 tags into `.src/`.

Results: [`results/summary.md`](results/summary.md) (committed), plus JUnit
XML and logs per run (not committed).
