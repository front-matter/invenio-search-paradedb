"""Translate the real InvenioRDM v14 mappings.

Snapshots in ``tests/snapshots/v14`` record the layout of every mapping; the
live test creates every index in ParadeDB. Regenerate the snapshots after an
intended translator change with ``UPDATE_SNAPSHOTS=1 uv run pytest``.
"""

import json
import os
from datetime import datetime
from pathlib import Path

import pytest
from conftest import V14, v14_body, v14_files

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.mapping import Kind, translate

SNAPSHOTS = Path(__file__).parent / "snapshots" / "v14"
FILES = v14_files()


def _id(path: Path) -> str:
    return str(path.relative_to(V14))


def _summary(path: Path) -> dict:
    layout = translate(v14_body(path))
    return {
        "columns": {c: t.cast_sql() for c, t in sorted(layout.columns.items())},
        "fields": {
            p: f"{s.kind.value} {s.column}"
            + (
                f" search={s.search_tokenizer.cast_sql()}"
                if s.search_tokenizer != s.tokenizer
                else ""
            )
            + (f" nested={s.nested_path}" if s.nested_path else "")
            for p, s in sorted(layout.fields.items())
        },
        "warnings": sorted(layout.warnings),
    }


@pytest.mark.parametrize("path", FILES, ids=_id)
def test_snapshot(path: Path) -> None:
    snapshot = SNAPSHOTS / path.relative_to(V14)
    summary = _summary(path)
    if os.environ.get("UPDATE_SNAPSHOTS"):
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    assert summary == json.loads(snapshot.read_text())


def test_fixtures_present() -> None:
    assert len(FILES) == 43


def test_record_mapping_essentials() -> None:
    path = V14 / "invenio-rdm-records/mappings/rdmrecords/records/record-v7.0.0.json"
    layout = translate(v14_body(path))
    fields = layout.fields
    assert fields["metadata.title"].kind is Kind.TEXT
    assert fields["metadata.title.keyword"].kind is Kind.KEYWORD
    assert fields["metadata.publication_date_range"].kind is Kind.RANGE
    assert fields["created"].kind is Kind.DATE
    assert fields["is_published"].kind is Kind.BOOLEAN
    assert fields["stats.this_version.views"].kind is Kind.NUMBER
    assert len(layout.columns) <= 31


@pytest.mark.paradedb
def test_create_all_in_paradedb(client: ParadeDBClient) -> None:
    """Every v14 mapping yields valid DDL for ParadeDB."""
    for i, path in enumerate(FILES):
        name = f"v14-{i:02d}-{path.stem}"
        body = v14_body(path)
        client.indices.create(
            index=name,
            body={
                "mappings": body.get("mappings", {}),
                "settings": body.get("settings", {}),
            },
        )
        assert client.indices.exists(name)
    assert len(client.indices.get("v14-*")) == len(FILES)


RDM_RECORD = Path(__file__).parent / "fixtures" / "rdm-record.json"


@pytest.mark.paradedb
def test_rdm_record_search(client: ParadeDBClient) -> None:
    """Index an RDM record with the v14 mapping and run RDM-style searches."""
    path = V14 / "invenio-rdm-records/mappings/rdmrecords/records/record-v7.0.0.json"
    client.indices.create(index="rdmrecords-records-record-v7.0.0", body=v14_body(path))
    client.indices.put_alias(
        index="rdmrecords-records-record-v7.0.0", name="rdmrecords-records"
    )
    record = json.loads(RDM_RECORD.read_text())
    client.index(
        index="rdmrecords-records",
        id=record["id"],
        body=record,
        version=3,
        version_type="external_gte",
    )
    other = {**record, "id": "efgh-5678"}
    other["metadata"] = {**record["metadata"], "title": "A survey of dog breeds"}
    other["created"] = "2026-02-01T00:00:00+00:00"
    other["stats"] = {"all_versions": {"unique_views": 99}}
    client.index(index="rdmrecords-records", id=other["id"], body=other)

    def search(query: dict, **body: object) -> list[str]:
        response = client.search(
            index="rdmrecords-records",
            body={"query": query, "track_total_hits": True, **body},
        )
        return [h["_id"] for h in response["hits"]["hits"]]

    published = {"bool": {"filter": [{"term": {"is_published": True}}]}}
    assert search({"query_string": {"query": "cat detection"}}) == ["abcd-1234"]
    assert search({"query_string": {"query": "CERN"}}) == ["abcd-1234", "efgh-5678"]
    assert search({"query_string": {"query": "doe AND breeds"}}) == ["efgh-5678"]
    assert search({"query_string": {"query": "metadata.subjects.subject:learning"}})
    assert search(
        {"query_string": {"query": 'metadata.creators.person_or_org.name:"Doe, Jane"'}}
    )
    assert search({"query_string": {"query": "pids.doi.identifier:10.1234\\/abcd"}})
    assert search(
        {
            "bool": {
                "must": [{"match_all": {}}],
                "filter": [
                    {"terms": {"metadata.resource_type.id": ["publication-article"]}},
                    {"term": {"access.record": "public"}},
                    {"term": {"versions.is_latest": True}},
                    {"term": {"parent.communities.ids": "comm-1"}},
                    {
                        "range": {
                            "metadata.publication_date_range": {
                                "gte": "2025",
                                "lte": "2025",
                            }
                        }
                    },
                ],
            }
        }
    ) == ["abcd-1234", "efgh-5678"]
    # RDM sort options: newest, mostviewed
    assert search(published, sort=[{"created": "desc"}]) == ["efgh-5678", "abcd-1234"]
    assert search(published, sort=[{"stats.all_versions.unique_views": "desc"}]) == [
        "efgh-5678",
        "abcd-1234",
    ]
    got = client.get(index="rdmrecords-records", id="abcd-1234")
    assert got["_version"] == 3
    assert got["_source"]["metadata"]["title"] == "Deep learning for cat detection"


@pytest.mark.paradedb
def test_rdm_facets(client: ParadeDBClient) -> None:
    """The aggregations RDM's search page requests (RDM_FACETS)."""
    path = V14 / "invenio-rdm-records/mappings/rdmrecords/records/record-v7.0.0.json"
    client.indices.create(index="rdmrecords-records", body=v14_body(path))
    record = json.loads(RDM_RECORD.read_text())
    client.index(index="rdmrecords-records", id=record["id"], body=record)
    other = json.loads(RDM_RECORD.read_text())
    other["id"] = "x2"
    other["access"]["status"] = "restricted"
    other["metadata"]["publication_date_range"] = {"gte": "2023-01-01"}
    other["metadata"]["resource_type"]["props"] = {"type": "dataset"}
    client.index(index="rdmrecords-records", id="x2", body=other)

    aggs = {
        "access_status": {"terms": {"field": "access.status"}},
        "file_type": {"terms": {"field": "files.types"}},
        "language": {"terms": {"field": "metadata.languages.id"}},
        "resource_type": {  # NestedTermsFacet
            "terms": {"field": "metadata.resource_type.props.type"},
            "aggs": {
                "inner": {"terms": {"field": "metadata.resource_type.props.subtype"}}
            },
        },
        "subject_combined": {  # CombinedTermsFacet
            "terms": {"field": "metadata.subjects.scheme"},
            "aggs": {
                "inner_custom": {
                    "terms": {
                        "field": "metadata.combined_subjects",
                        "include": "custom::.*",
                    }
                }
            },
        },
        "publication_date": {  # DateFacet
            "date_histogram": {
                "field": "metadata.publication_date_range",
                "calendar_interval": "year",
                "format": "yyyy",
                "min_doc_count": 0,
                "hard_bounds": {"min": "1800", "max": "now/y"},
            }
        },
    }
    result = client.search(
        index="rdmrecords-records",
        body={"query": {"match_all": {}}, "aggs": aggs, "size": 10},
    )["aggregations"]

    def keys(agg: dict) -> list:
        return [(b["key"], b["doc_count"]) for b in agg["buckets"]]

    assert keys(result["access_status"]) == [("open", 1), ("restricted", 1)]
    assert keys(result["file_type"]) == [("pdf", 2)]
    assert keys(result["language"]) == [("eng", 2)]
    assert keys(result["resource_type"]) == [("dataset", 1), ("publication", 1)]
    publication = result["resource_type"]["buckets"][1]
    assert keys(publication["inner"]) == [("publication-article", 1)]
    custom = result["subject_combined"]["buckets"][0]
    assert keys(custom["inner_custom"]) == [("custom::Machine learning", 2)]
    years = [
        (b["key_as_string"], b["doc_count"])
        for b in result["publication_date"]["buckets"]
    ]
    # 2025 (June) for the first record; 2023 until now for the open range
    assert years[0] == ("2023", 1)
    assert ("2025", 2) in years
    assert years[-1][0] == str(datetime.now().year)
