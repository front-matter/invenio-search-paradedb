"""Benchmark InvenioRDM-style searches on ParadeDB and OpenSearch.

Indexes the same synthetic RDM records (the v14 record mapping, the facets of
InvenioRDM Starter) into both, then times the same search bodies. Run from
the repository root with ParadeDB (``docker compose up -d``) and OpenSearch
(``docker compose -f integration/compose.yml up -d opensearch``)::

    uv run python benchmark/bench.py --docs 100000 --load
    uv run python benchmark/bench.py --docs 100000          # searches only

Both run on the same machine; times are end to end from this process
(Python client, network, server).
"""

import argparse
import copy
import json
import os
import random
import statistics
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from opensearchpy import OpenSearch, helpers
from sqlalchemy import create_engine, text

from invenio_search_paradedb.client import ParadeDBClient

ROOT = Path(__file__).resolve().parent.parent
MAPPING = (
    ROOT / "tests/fixtures/v14/invenio-rdm-records/mappings/rdmrecords/records"
    "/record-v7.0.0.json"
)
FACETS = json.loads((Path(__file__).parent / "facets.json").read_text())
INDEX = "bench-rdmrecords-records"
SCHEMA = "bench"
WORDS = (
    "data analysis model learning climate ocean protein network graph neural "
    "quantum energy soil water urban health cancer genome cell imaging deep "
    "survey history language music archive software library open science "
    "python research method review study evidence policy economic social"
).split()
SORT_FIELDS = [
    "-metadata.publication_date",
    "metadata.publication_date",
    "-created",
    "created",
    "-custom_fields.pidbox:citation_count",
]


def documents(count: int) -> Iterator[dict[str, Any]]:
    """Synthetic records with realistic facet and text variety (seeded)."""
    base = json.loads((ROOT / "tests/fixtures/rdm-record.json").read_text())
    rnd = random.Random(1)
    for i in range(count):
        d = copy.deepcopy(base)
        d["id"] = f"rec-{i}"
        year, month, day = (
            rnd.randint(1990, 2026),
            rnd.randint(1, 12),
            rnd.randint(1, 28),
        )
        precision = rnd.random()
        if precision < 0.5:
            date = f"{year}-{month:02d}-{day:02d}"
            rng = {"gte": date, "lte": date}
        elif precision < 0.8:
            date = f"{year}-{month:02d}"
            rng = {"gte": f"{date}-01", "lte": f"{date}-28"}
        else:
            date = str(year)
            rng = {"gte": f"{date}-01-01", "lte": f"{date}-12-31"}
        meta = d["metadata"]
        meta["publication_date"] = date
        meta["publication_date_range"] = rng
        meta["title"] = " ".join(rnd.choices(WORDS, k=rnd.randint(4, 10)))
        meta["description"] = " ".join(rnd.choices(WORDS, k=rnd.randint(20, 60)))
        meta["languages"] = [{"id": rnd.choice(["eng", "deu", "fra", "spa"])}]
        sub = rnd.choice(
            ["publication-article", "publication-preprint", "dataset", "software"]
        )
        meta["resource_type"]["props"] = {"type": sub.split("-")[0], "subtype": sub}
        meta["subjects"] = [
            {"id": f"https://openalex.org/fields/{rnd.randint(1, 26)}"},
            {"id": f"https://openalex.org/subfields/{rnd.randint(1, 252)}"},
        ]
        meta["funding"] = [{"funder": {"id": f"f{rnd.randint(1, 200)}"}}]
        meta["creators"][0]["affiliations"] = [{"id": f"aff{rnd.randint(1, 3000)}"}]
        meta["rights"] = [{"id": rnd.choice(["cc-by-4.0", "cc0-1.0", "mit"])}]
        meta["related_identifiers"] = [
            {"relation_type": {"id": rnd.choice(["iscitedby", "references"])}}
        ]
        meta["references"] = [{"scheme": rnd.choice(["doi", "url"])}] * rnd.randint(
            0, 3
        )
        d["created"] = f"{year}-{month:02d}-{day:02d}T10:00:00+00:00"
        d["custom_fields"] = {
            "pidbox:cited": rnd.choice(["yes", "no"]),
            "pidbox:citation_count": rnd.randint(0, 500),
        }
        d["files"]["types"] = rnd.sample(["pdf", "zip", "csv"], rnd.randint(0, 2))
        d["parent"]["communities"] = {"ids": [f"comm-{rnd.randint(1, 20)}"]}
        yield d


def body(
    query: dict[str, Any], aggs: dict[str, Any], community: str | None, sort: Any
) -> dict[str, Any]:
    """An RDM records search: public, latest versions, optional community."""
    filters: list[dict[str, Any]] = [
        {"term": {"access.record": "public"}},
        {"term": {"versions.is_latest": True}},
    ]
    if community:
        filters.append({"term": {"parent.communities.ids": community}})
    result = {
        "query": {"bool": {"must": [query], "filter": filters}},
        "size": 10,
        "track_total_hits": True,
        "aggs": aggs,
    }
    if sort:
        result["sort"] = sort
    return result


NEWEST = [{"metadata.publication_date": "desc"}, {"created": "desc"}]
PYTHON = {"query_string": {"query": "python"}}
TWO_WORDS = {"query_string": {"query": "climate ocean"}}
ALL = {"match_all": {}}
SCENARIOS = [
    ("All records, newest, 12 facets", body(ALL, FACETS, None, NEWEST)),
    ("All records, newest, no facets", body(ALL, {}, None, NEWEST)),
    ("Community, newest, 12 facets", body(ALL, FACETS, "comm-3", NEWEST)),
    ("q=python, best match, 12 facets", body(PYTHON, FACETS, None, None)),
    ("q=python in community, 12 facets", body(PYTHON, FACETS, "comm-3", None)),
    ("q=climate ocean, best match, no facets", body(TWO_WORDS, {}, None, None)),
    (
        "Most cited, no facets",
        body(ALL, {}, None, [{"custom_fields.pidbox:citation_count": "desc"}]),
    ),
]


def mapping() -> dict[str, Any]:
    """The v14 record mapping plus the Starter's citation fields."""
    data = json.loads(MAPPING.read_text())
    data["mappings"]["properties"]["custom_fields"]["properties"] = {
        "pidbox:cited": {"type": "keyword"},
        "pidbox:citation_count": {"type": "long"},
    }
    return data


def load_paradedb(client: ParadeDBClient, engine: Any, count: int) -> float:
    """Re-create the index in ParadeDB and bulk index; return seconds."""
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
    client.catalog._ready = False
    data = mapping()
    data["settings"]["index.paradedb.sort_fields"] = SORT_FIELDS
    client.indices.create(index=INDEX, body=data)
    start = time.perf_counter()
    helpers.bulk(
        client,
        ({"_index": INDEX, "_id": d["id"], "_source": d} for d in documents(count)),
        chunk_size=500,
    )
    seconds = time.perf_counter() - start
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f'VACUUM ANALYZE {SCHEMA}."{INDEX}"'))
    return seconds


def load_opensearch(client: OpenSearch, count: int) -> float:
    """Re-create the index in OpenSearch and bulk index; return seconds."""
    client.indices.delete(index=INDEX, ignore=[404])
    data = mapping()
    data["settings"]["index.number_of_replicas"] = 0
    client.indices.create(index=INDEX, body=data)
    start = time.perf_counter()
    helpers.bulk(
        client,
        ({"_index": INDEX, "_id": d["id"], "_source": d} for d in documents(count)),
        chunk_size=500,
        request_timeout=120,
    )
    client.indices.refresh(index=INDEX)
    seconds = time.perf_counter() - start
    client.indices.forcemerge(index=INDEX, max_num_segments=1, request_timeout=600)
    return seconds


def timed(
    search: Any, search_body: dict[str, Any], runs: int
) -> tuple[float, float, int]:
    """Median and p95 in ms over ``runs`` (after two warm-up runs), and hits."""
    for _ in range(2):
        response = search(search_body)
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        response = search(search_body)
        times.append((time.perf_counter() - start) * 1000)
    times.sort()
    p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
    return statistics.median(times), p95, response["hits"]["total"]["value"]


def main() -> None:
    """Index (with ``--load``) and run the searches on both backends."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--docs", type=int, default=100_000)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--load", action="store_true", help="(re)index first")
    parser.add_argument(
        "--paradedb",
        default=os.environ.get(
            "PARADEDB_TEST_URI",
            "postgresql+psycopg2://invenio:invenio@localhost:5432/invenio",
        ),
    )
    parser.add_argument("--opensearch", default="http://localhost:9200")
    args = parser.parse_args()

    engine = create_engine(args.paradedb)
    paradedb = ParadeDBClient(engine, SCHEMA)
    opensearch = OpenSearch(args.opensearch, timeout=120)

    if args.load:
        for name, load in (
            ("ParadeDB", lambda: load_paradedb(paradedb, engine, args.docs)),
            ("OpenSearch", lambda: load_opensearch(opensearch, args.docs)),
        ):
            seconds = load()
            print(
                f"{name}: indexed {args.docs:,} docs in {seconds:.0f} s "
                f"({args.docs / seconds:,.0f} docs/s)",
                flush=True,
            )

    print(f"\n{args.docs:,} records, median / p95 of {args.runs} runs (ms)\n")
    print("| Search | Hits | ParadeDB | OpenSearch |")
    print("|---|---:|---:|---:|")
    for label, search_body in SCENARIOS:
        pdb = timed(
            lambda b: paradedb.search(index=INDEX, body=b), search_body, args.runs
        )
        ops = timed(
            lambda b: opensearch.search(index=INDEX, body=b), search_body, args.runs
        )
        hits = f"{pdb[2]:,}" if pdb[2] == ops[2] else f"{pdb[2]:,} / {ops[2]:,}"
        print(
            f"| {label} | {hits} | {pdb[0]:.0f} / {pdb[1]:.0f} "
            f"| {ops[0]:.0f} / {ops[1]:.0f} |",
            flush=True,
        )


if __name__ == "__main__":
    main()
