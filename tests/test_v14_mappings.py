"""Translate the real InvenioRDM v14 mappings.

Snapshots in ``tests/snapshots/v14`` record the layout of every mapping; the
live test creates every index in ParadeDB. Regenerate the snapshots after an
intended translator change with ``UPDATE_SNAPSHOTS=1 uv run pytest``.
"""

import json
import os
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
