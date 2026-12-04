from typing import Any

import pytest

from invenio_search_paradedb.exceptions import MappingConflictError
from invenio_search_paradedb.templates import (
    field_paths,
    find_field,
    matches,
    merge_mappings,
    normalize_settings,
    resolve_templates,
)


@pytest.mark.parametrize(
    "settings",
    [
        {"number_of_shards": 1, "analysis": {"analyzer": {"a": {"type": "simple"}}}},
        {"index": {"number_of_shards": 1}, "analysis.analyzer.a.type": "simple"},
        {"index.number_of_shards": 1, "index.analysis.analyzer.a.type": "simple"},
    ],
)
def test_normalize_settings(settings: dict[str, Any]) -> None:
    assert normalize_settings(settings) == {
        "index": {
            "number_of_shards": 1,
            "analysis": {"analyzer": {"a": {"type": "simple"}}},
        }
    }


def test_normalize_settings_keeps_lists() -> None:
    settings = {"analysis": {"analyzer": {"a": {"filter": ["lowercase"]}}}}
    assert normalize_settings(settings)["index"]["analysis"]["analyzer"]["a"] == {
        "filter": ["lowercase"]
    }


BASE = {
    "dynamic": "strict",
    "properties": {
        "title": {"type": "text", "analyzer": "standard"},
        "meta": {"properties": {"a": {"type": "keyword"}}},
        "custom_fields": {"type": "object", "properties": {}},
    },
}


def test_merge_adds_fields() -> None:
    merged = merge_mappings(
        BASE,
        {
            "properties": {
                "title": {
                    "type": "text",
                    "analyzer": "standard",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                "meta": {"properties": {"b": {"type": "long"}}},
                "custom_fields": {"properties": {"cf:x": {"type": "keyword"}}},
            }
        },
    )
    props = merged["properties"]
    assert props["title"]["fields"] == {"keyword": {"type": "keyword"}}
    assert set(props["meta"]["properties"]) == {"a", "b"}
    assert props["custom_fields"]["properties"]["cf:x"] == {"type": "keyword"}
    assert merged["dynamic"] == "strict"
    assert BASE["properties"]["custom_fields"]["properties"] == {}  # not mutated


@pytest.mark.parametrize(
    "update",
    [
        {"properties": {"title": {"type": "keyword"}}},
        {"properties": {"title": {"type": "text", "analyzer": "simple"}}},
        {"properties": {"meta": {"type": "keyword"}}},
        {"properties": {"meta": {"type": "nested"}}},
        {"properties": {"meta": {"properties": {"a": {"type": "long"}}}}},
    ],
)
def test_merge_conflicts(update: dict[str, Any]) -> None:
    with pytest.raises(MappingConflictError):
        merge_mappings(BASE, update)


def test_merge_non_strict_overrides() -> None:
    merged = merge_mappings(
        BASE, {"properties": {"title": {"type": "keyword"}}}, strict=False
    )
    assert merged["properties"]["title"]["type"] == "keyword"


LEGACY = {
    "low": {"index_patterns": ["events-*"], "order": 0, "settings": {"a": 1}},
    "high": {
        "index_patterns": "events-stats-*",
        "order": 5,
        "settings": {"a": 2},
        "mappings": {"properties": {"x": {"type": "keyword"}}},
        "aliases": {"events-stats": {}},
    },
    "other": {"index_patterns": ["foo-*"], "settings": {"a": 3}},
}
COMPONENTS = {
    "base": {"template": {"mappings": {"properties": {"c": {"type": "long"}}}}},
}
COMPOSABLE = {
    "logs": {
        "index_patterns": ["logs-*"],
        "priority": 10,
        "composed_of": ["base", "missing"],
        "template": {"settings": {"b": 1}, "mappings": {"properties": {"d": {}}}},
        "data_stream": {},
    },
    "logs-low": {"index_patterns": ["logs-*"], "priority": 1, "template": {}},
}


def test_legacy_templates_merge_by_order() -> None:
    settings, mappings, aliases, data_stream = resolve_templates(
        "events-stats-record-view-2026-12", LEGACY, {}, {}
    )
    assert settings == {"index": {"a": 2}}
    assert mappings == {"properties": {"x": {"type": "keyword"}}}
    assert aliases == {"events-stats": {}}
    assert data_stream is None


def test_composable_template_wins() -> None:
    legacy = {"all": {"index_patterns": ["*"], "settings": {"z": 1}}}
    settings, mappings, _, data_stream = resolve_templates(
        "logs-app", legacy, COMPOSABLE, COMPONENTS
    )
    assert settings == {"index": {"b": 1}}
    assert set(mappings["properties"]) == {"c", "d"}
    assert data_stream == {}


def test_no_template() -> None:
    assert resolve_templates("x", LEGACY, COMPOSABLE, COMPONENTS) == (
        {"index": {}},
        {},
        {},
        None,
    )


def test_matches() -> None:
    assert matches("events-x", {"index_patterns": "events-*"})
    assert not matches("x-events", {"index_patterns": ["events-*"]})


def test_find_field_and_paths() -> None:
    mappings = merge_mappings(
        BASE,
        {
            "properties": {
                "title": {
                    "type": "text",
                    "analyzer": "standard",
                    "fields": {"keyword": {"type": "keyword"}},
                }
            }
        },
    )
    assert find_field(mappings, "meta.a") == ("a", {"type": "keyword"})
    assert find_field(mappings, "title.keyword") == ("keyword", {"type": "keyword"})
    assert find_field(mappings, "nope") is None
    assert field_paths(mappings) == [
        "title",
        "title.keyword",
        "meta",
        "meta.a",
        "custom_fields",
    ]


def test_expand_dots() -> None:
    from invenio_search_paradedb.templates import expand_dots

    assert expand_dots(
        {
            "custom_fields.color": {"type": "keyword"},
            "custom_fields.size.value": {"type": "long"},
            "custom_fields": {"properties": {"old": {"type": "text"}}},
            "plain": {"type": "keyword"},
        }
    ) == {
        "custom_fields": {
            "properties": {
                "color": {"type": "keyword"},
                "size": {"properties": {"value": {"type": "long"}}},
                "old": {"type": "text"},
            }
        },
        "plain": {"type": "keyword"},
    }


def test_merge_dotted_custom_fields() -> None:
    """invenio-records-resources' custom-fields CLI sends dotted names."""
    merged = merge_mappings(
        BASE, {"properties": {"custom_fields.cf": {"type": "text"}}}
    )
    assert merged["properties"]["custom_fields"] == {
        "type": "object",
        "properties": {"cf": {"type": "text"}},
    }
