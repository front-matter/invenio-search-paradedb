from typing import Any

import pytest

from invenio_search_paradedb.exceptions import MapperParsingError
from invenio_search_paradedb.mapping import (
    KW_COLUMN,
    Kind,
    normalize_date,
    normalize_number,
    translate,
)

SETTINGS = {
    "analysis": {
        "analyzer": {
            "accent": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding"]}
        }
    }
}

MAPPINGS: dict[str, Any] = {
    "dynamic": "strict",
    "properties": {
        "id": {"type": "keyword"},
        "title": {
            "type": "text",
            "analyzer": "accent",
            "fields": {"keyword": {"type": "keyword", "ignore_above": 10}},
        },
        "creators": {
            "properties": {
                "name": {"type": "text", "copy_to": "all_names"},
                "orcid": {"type": "keyword"},
            }
        },
        "all_names": {"type": "keyword"},
        "views": {"type": "integer"},
        "score": {"type": "double"},
        "created": {"type": "date"},
        "epoch": {"type": "date", "format": "epoch_second"},
        "is_published": {"type": "boolean"},
        "period": {"type": "date_range"},
        "secret": {"type": "object", "enabled": False},
        "geo": {"type": "geo_point"},
        "org": {"type": "nested", "properties": {"id": {"type": "keyword"}}},
        "meta": {"type": "flat_object"},
        "relation": {"type": "join", "relations": {"request": "event"}},
        "loose": {"type": "object", "dynamic": "true"},
        "ignored": {"type": "object", "dynamic": "false"},
        "suggest": {"type": "search_as_you_type"},
    },
}


@pytest.fixture
def layout():
    return translate({"mappings": MAPPINGS, "settings": SETTINGS})


def test_columns(layout) -> None:
    casts = {c: t.cast_sql() for c, t in layout.columns.items()}
    assert casts[KW_COLUMN] == "pdb.literal"
    assert "pdb.unicode_words" in casts.values()
    assert "pdb.unicode_words('ascii_folding=true','lowercase=true')" in casts.values()
    assert "pdb.edge_ngram(1,20,'lowercase=true')" in casts.values()


@pytest.mark.parametrize(
    ("path", "kind", "literal"),
    [
        ("id", Kind.KEYWORD, True),
        ("title", Kind.TEXT, False),
        ("title.keyword", Kind.KEYWORD, True),
        ("creators.name", Kind.TEXT, False),
        ("views", Kind.NUMBER, True),
        ("created", Kind.DATE, True),
        ("is_published", Kind.BOOLEAN, True),
        ("period", Kind.RANGE, True),
        ("geo", Kind.IGNORED, True),
        ("meta", Kind.KEYWORD, True),
        ("relation", Kind.KEYWORD, True),
        ("relation.parent", Kind.KEYWORD, True),
        ("suggest._index_prefix", Kind.TEXT, False),
    ],
)
def test_field_kinds(layout, path: str, kind: Kind, literal: bool) -> None:
    spec = layout.fields[path]
    assert spec.kind is kind
    assert (spec.column == KW_COLUMN) is literal
    assert spec.index_field == f"{spec.column}.{path}"


def test_multi_field_source(layout) -> None:
    assert layout.fields["title.keyword"].source == "title"
    assert layout.fields["suggest._2gram"].source == "suggest"


def test_nested_path(layout) -> None:
    assert layout.fields["org.id"].nested_path == "org"
    assert layout.fields["id"].nested_path is None


def test_warnings(layout) -> None:
    assert any("geo_point" in w for w in layout.warnings)


def test_project(layout) -> None:
    projections, new = layout.project(
        {
            "id": "abc",
            "title": "Über Cats and Dogs",
            "creators": [
                {"name": "Doe, Jane", "orcid": "0000-0001"},
                {"name": "Roe, R"},
            ],
            "views": "12",
            "score": 1.5,
            "created": "2020-01-02",
            "epoch": 1600000000,
            "is_published": "true",
            "period": {"gte": "2020", "lte": "2021-06"},
            "secret": {"anything": [1, {"x": 2}]},
            "geo": {"lat": 1, "lon": 2},
            "org": [{"id": "o1"}, {"id": "o2"}],
            "meta": {"a": {"b": "c"}, "d": 1},
            "relation": {"name": "event", "parent": "req1"},
            "ignored": {"anything": "x"},
            "suggest": "Hello",
        }
    )
    assert new == {}
    kw = projections[KW_COLUMN]
    assert kw["id"] == "abc"
    assert "title.keyword" not in kw  # longer than ignore_above
    assert kw["creators.orcid"] == "0000-0001"
    assert kw["all_names"] == ["Doe, Jane", "Roe, R"]
    assert kw["views"] == 12
    assert kw["score"] == 1.5
    assert kw["created"] == "2020-01-02T00:00:00Z"
    assert kw["epoch"] == "2020-09-13T12:26:40Z"
    assert kw["is_published"] is True
    assert kw["period.gte"] == "2020-01-01T00:00:00Z"
    assert kw["period.lte"] == "2021-06-01T00:00:00Z"
    assert kw["org.id"] == ["o1", "o2"]
    assert kw["meta.a.b"] == "c"
    assert kw["meta"] == ["c", "1"]
    assert kw["relation.name"] == "event"
    assert kw["relation.parent"] == "req1"
    assert not any(k.startswith(("secret", "geo", "ignored")) for k in kw)

    text_columns = {c: v for c, v in projections.items() if c != KW_COLUMN}
    flat = {k: v for values in text_columns.values() for k, v in values.items()}
    assert flat["title"] == "Über Cats and Dogs"
    assert flat["creators.name"] == ["Doe, Jane", "Roe, R"]
    assert flat["suggest"] == flat["suggest._index_prefix"] == "Hello"
    title_col = layout.fields["title"].column
    assert projections[title_col]["title"] == "Über Cats and Dogs"


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        ({"unknown": 1}, "strict"),
        ({"views": "many"}, "cannot parse"),
        ({"created": "yesterday"}, "failed to parse date"),
        ({"is_published": "yes"}, "boolean"),
        ({"id": {"a": 1}}, "non-object field"),
        ({"period": "2020"}, "needs an object"),
    ],
)
def test_project_rejects(layout, doc: dict, message: str) -> None:
    with pytest.raises(MapperParsingError, match=message):
        layout.project(doc)


def test_strict_error_type(layout) -> None:
    with pytest.raises(MapperParsingError) as info:
        layout.project({"unknown": 1})
    assert info.value.error_type == "strict_dynamic_mapping_exception"


def test_dynamic_defaults(layout) -> None:
    projections, new = layout.project(
        {
            "loose": {
                "s": "hello",
                "n": 3,
                "f": 1.5,
                "b": False,
                "d": "2024-03-01",
                "o": {"inner": "x"},
                "null": None,
            }
        }
    )
    props = new["loose"]["properties"]
    assert props["s"] == {
        "type": "text",
        "fields": {"keyword": {"type": "keyword", "ignore_above": 256}},
    }
    assert props["n"] == {"type": "long"}
    assert props["f"] == {"type": "float"}
    assert props["b"] == {"type": "boolean"}
    assert props["d"] == {"type": "date"}
    assert props["o"]["properties"]["inner"]["type"] == "text"
    assert "null" not in props
    kw = projections[KW_COLUMN]
    assert kw["loose.s.keyword"] == "hello"
    assert kw["loose.n"] == 3
    assert kw["loose.d"] == "2024-03-01T00:00:00Z"
    assert kw["loose.o.inner.keyword"] == "x"
    # The layout only learns new fields once their mapping is stored.
    assert "loose.s" not in layout.fields
    _, again = layout.project({"loose": {"s": "x"}})
    assert again == {"loose": {"properties": {"s": props["s"]}}}


DYNAMIC_TEMPLATES = {
    "dynamic_templates": [
        {
            "i18n_title": {
                "match_mapping_type": "string",
                "path_match": "title.*",
                "mapping": {"type": "text", "analyzer": "accent"},
            }
        },
        {"ids": {"path_match": "ids.*", "mapping": {"type": "keyword"}}},
        {
            "named": {
                "match": "*_count",
                "unmatch": "skip_*",
                "mapping": {"type": "integer", "meta": {"name": "{name}"}},
            }
        },
    ],
    "properties": {},
}


def test_dynamic_templates() -> None:
    layout = translate({"mappings": DYNAMIC_TEMPLATES, "settings": SETTINGS})
    # the analyzer used by a dynamic template has a column from the start
    accent = "pdb.unicode_words('ascii_folding=true','lowercase=true')"
    assert accent in {t.cast_sql() for t in layout.columns.values()}

    projections, new = layout.project(
        {
            "title": {"en": "Hello", "de": "Hallo"},
            "ids": {"doi": "10.1/x", "num": 5},
            "a_count": "7",
            "skip_count": 8,
        }
    )
    assert new["title"]["properties"]["en"] == {"type": "text", "analyzer": "accent"}
    assert new["ids"]["properties"]["num"] == {"type": "keyword"}
    # no match_mapping_type: the template applies to strings, too
    assert new["a_count"] == {"type": "integer", "meta": {"name": "a_count"}}
    assert new["skip_count"] == {"type": "long"}
    assert projections[KW_COLUMN]["ids.num"] == "5"
    assert projections[KW_COLUMN]["a_count"] == 7
    accent_col = next(c for c, t in layout.columns.items() if t.cast_sql() == accent)
    assert projections[accent_col] == {"title.en": "Hello", "title.de": "Hallo"}

    # once its mapping is stored, a field is no longer new
    merged = translate(
        {
            "mappings": {
                **DYNAMIC_TEMPLATES,
                "properties": {"a_count": new["a_count"]},
            },
            "settings": SETTINGS,
        }
    )
    _, new = merged.project({"a_count": 3})
    assert new == {}


@pytest.mark.parametrize(
    ("value", "fmt", "expected"),
    [
        ("2020", None, "2020-01-01T00:00:00Z"),
        ("2020-05", None, "2020-05-01T00:00:00Z"),
        ("2020-05-06", None, "2020-05-06T00:00:00Z"),
        ("2020-05-06T07:08:09", None, "2020-05-06T07:08:09Z"),
        ("2020-05-06T07:08:09.123456+02:00", None, "2020-05-06T05:08:09.123456Z"),
        ("2020-05-06 07:08:09", None, "2020-05-06T07:08:09Z"),
        (1588748889000, None, "2020-05-06T07:08:09Z"),
        ("1588748889", "epoch_second", "2020-05-06T07:08:09Z"),
        ("0900-01-01", None, "0900-01-01T00:00:00Z"),  # four digits on Linux too
    ],
)
def test_normalize_date(value: Any, fmt: str | None, expected: str) -> None:
    assert normalize_date(value, fmt) == expected


@pytest.mark.parametrize(
    ("value", "os_type", "expected"),
    [("3", "long", 3), (3.9, "integer", 3), ("1.5", "float", 1.5), (2, "double", 2)],
)
def test_normalize_number(value: Any, os_type: str, expected: Any) -> None:
    assert normalize_number(value, os_type) == expected


@pytest.mark.parametrize("value", [True, "nan", "inf", "x"])
def test_normalize_number_rejects(value: Any) -> None:
    with pytest.raises(MapperParsingError):
        normalize_number(value, "long")
