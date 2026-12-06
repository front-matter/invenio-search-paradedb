# Benchmark: ParadeDB and OpenSearch

[`bench.py`](bench.py) indexes the same synthetic InvenioRDM records into
ParadeDB (this package) and OpenSearch, then times the same search requests:
the v14 record mapping, InvenioRDM's records search (public, latest versions,
optionally one community) and the 12 facets of InvenioRDM Starter
([`facets.json`](facets.json)), including the publication date histogram.

```bash
docker compose up -d                                      # ParadeDB
docker compose -f integration/compose.yml up -d opensearch
uv run python benchmark/bench.py --docs 100000 --load     # index, then search
uv run python benchmark/bench.py --docs 100000            # search only
```

## Results (2026-12-05, invenio-search-paradedb 0.2.1)

100,000 records; median / 95th percentile of 20 runs, in milliseconds,
measured end to end from the Python client.

| Search | Hits | ParadeDB | OpenSearch |
|---|---:|---:|---:|
| All records, newest, 12 facets | 100,000 | 89 / 137 | 75 / 107 |
| All records, newest, no facets | 100,000 | 16 / 66 | 6 / 6 |
| Community, newest, 12 facets | 5,012 | 67 / 81 | 22 / 33 |
| q=python, best match, 12 facets | 68,990 | 97 / 119 | 62 / 158 |
| q=python in community, 12 facets | 3,462 | 79 / 141 | 20 / 25 |
| q=climate ocean, best match, no facets | 89,797 | 40 / 81 | 14 / 16 |
| Most cited, no facets | 100,000 | 14 / 39 | 5 / 8 |

Bulk indexing (500 documents per request, through the client):

| | Documents/s | 100,000 records | 1M records (extrapolated) |
|---|---:|---:|---:|
| ParadeDB | 1,023 | 98 s | 16 min |
| OpenSearch | 5,059 | 20 s | 3 min |

A full InvenioRDM re-index takes longer on both, because each record is
loaded and serialised before it is indexed.

## Reading the numbers

- Searches with facets over many hits are close: 89 against 75 ms for all
  records, 97 against 62 ms for a full-text search matching 69,000.
- Small result sets pay a fixed cost on ParadeDB: about 60 ms for the 12
  facets whatever the number of hits, against about 20 ms for OpenSearch.
- Searches without facets take 14–40 ms, 2–3 times OpenSearch's time.
- Everything stays under 100 ms (median) at 100,000 records.
- On a hosted database, add one network round trip per statement: a search
  takes 3 statements, 4 with facets.

Before 0.2.0 the first row took 1.2 s at 40,000 records and the sorted searches
read every matching document; the changes are listed in
[CHANGES.md](../CHANGES.md).

## Setup

- MacBook (10 CPUs), Docker with 8 GB of memory, both servers at the same
  time; ParadeDB `paradedb/paradedb:0.27.1-pg18` with default settings,
  OpenSearch 2.19.1 single node with a 1 GB heap and no replicas.
- After loading: `VACUUM ANALYZE` on ParadeDB, a force merge to one segment on
  OpenSearch (both excluded from the indexing time).
- ParadeDB sorts from sort columns for the publication date, creation date and
  citation count (`index.paradedb.sort_fields`).
- Records: dates from 1990 to 2026 (half exact days, the rest months or
  years), titles and descriptions from a 40-word vocabulary (so `python`
  matches most records), 20 communities, 3,000 affiliations, 200 funders.

Not measured yet: 1M records, concurrent load, and searches that depend on
text analysis.

## Diagnosing a running instance

[`diagnose.py`](diagnose.py) runs one InvenioRDM records search inside a web
or worker container, with the instance's configuration and database, as an
anonymous user. It prints the request body, the time of every SQL statement
(SQL against Python time), `EXPLAIN (ANALYZE, BUFFERS)` of the search
statements, the server settings, the size and segments of the search indexes
and, if `pg_stat_statements` is installed, the slowest statements.

```bash
# arguments: community slug (- for all records), query, sort
docker exec -i <web-container> python - joss "" newest < benchmark/diagnose.py
```

It only reads, but `EXPLAIN ANALYZE` runs the search again: prefer a
community to all records on a small database server.
